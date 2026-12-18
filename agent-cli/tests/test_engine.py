"""DayCut engine 单元测试（v0.2 帧整数模型 + v0.3.1 十轮回归 + v0.3.2 超负荷回归）。

原 v0.1 六项语义保留，时长断言改走 v0.2 帧真源：
clip_dur_f（帧）与 clip_duration_s（秒）；秒镜像 start/in_point/out_point
在 _sync_all 后核对。新增覆盖：v1→v2 迁移、revision 冲突、原子写、
关键帧求值、validate 拒绝、SRT/ASS 解析、patch 批量撤销、compact、
split 关键帧分段。
"""
import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "app"))
import engine


def video_media(mid="m1", dur=10.0):
    return {"id": mid, "path": f"/nonexistent/{mid}.mp4", "name": f"{mid}.mp4",
            "kind": "video", "duration": dur, "width": 640, "height": 360,
            "has_video": True, "has_audio": True,
            "video_codec": "h264", "audio_codec": "aac"}


def audio_media(mid="ma1", dur=10.0):
    return {"id": mid, "path": f"/nonexistent/{mid}.m4a", "name": f"{mid}.m4a",
            "kind": "audio", "duration": dur, "width": 0, "height": 0,
            "has_video": False, "has_audio": True,
            "video_codec": "", "audio_codec": "aac"}


class FakeMedia(unittest.TestCase):
    """原六项（v0.2 帧语义适配）。"""

    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"].append(video_media())

    def test_add_trim_split(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 1, 7)
        # v0.2: 6s @30fps = 180 帧；秒走 clip_duration_s
        self.assertEqual(engine.clip_dur_f(c), 180)
        self.assertAlmostEqual(engine.clip_duration_s(self.p, c), 6.0)
        self.assertEqual((c["start_f"], c["in_f"], c["out_f"]), (0, 30, 210))
        r = engine.split_clip(self.p, c["id"], 3.0)
        self.assertAlmostEqual(engine.clip_duration_s(self.p, r["left"]), 3.0)
        self.assertAlmostEqual(r["right"]["in_point"], 4.0)
        self.assertEqual(r["right"]["in_f"], 120)

    def test_ripple_remove(self):
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 4)
        b = engine.add_clip(self.p, "m1", "V1", 4, 4, 8)
        engine.remove_clip(self.p, a["id"], ripple=True)
        self.assertEqual(b["start_f"], 0)
        self.assertAlmostEqual(b["start"], 0.0)

    def test_undo_redo(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 4)
        engine.undo(self.p)
        self.assertEqual(engine.project_info(self.p)["clip_count"], 0)
        engine.redo(self.p)
        self.assertEqual(engine.project_info(self.p)["clip_count"], 1)

    def test_transition_overlap(self):
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 5)
        b = engine.add_clip(self.p, "m1", "V1", 5, 5, 9)
        engine.add_transition(self.p, a["id"], b["id"], 1.0, "cross_dissolve")
        # 帧真源：b 起始帧 150→120（4.0s）；秒镜像在 sync 后核对
        self.assertEqual(b["start_f"], 120)
        engine._sync_all(self.p)
        self.assertAlmostEqual(b["start"], 4.0)
        self.assertAlmostEqual(engine.project_duration(self.p), 8.0)
        self.assertEqual(engine.project_duration_f(self.p), 240)

    def test_title_and_set(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 5)
        engine.set_clip(self.p, c["id"], speed=2.0, volume=0.5, brightness=0.1)
        self.assertAlmostEqual(engine.clip_duration_s(self.p, c), 2.5)
        t = engine.add_title(self.p, "标题", 1, 2)
        self.assertEqual(t["track_id"], "T1")

    def test_speed_atempo(self):
        self.assertIn("atempo=2.0", engine._atempo(4.0))


class MigrationTest(unittest.TestCase):
    """① v1（秒制）→ v2（帧整数）自动迁移。"""

    def _write_v1(self, path):
        v1 = {
            "version": 1, "app": "CanvasPR", "name": "旧工程",
            "width": 640, "height": 360, "fps": 30,
            "media": [{"id": "m1", "path": "/nonexistent/a.mp4", "name": "a.mp4",
                       "kind": "video", "duration": 10.0, "width": 640, "height": 360,
                       "has_video": True, "has_audio": True,
                       "video_codec": "h264", "audio_codec": "aac"}],
            "tracks": [
                {"id": "V1", "kind": "video", "label": "V1", "clips": [
                    {"id": "c1", "media_id": "m1", "track_id": "V1",
                     "start": 1.0, "in_point": 0.5, "out_point": 3.5,
                     "speed": 1.0, "volume": 1.0, "opacity": 1.0}]},
                {"id": "A1", "kind": "audio", "label": "A1", "clips": []},
                {"id": "T1", "kind": "title", "label": "T1 标题", "clips": []},
            ],
            "transitions": [{"id": "x1", "track_id": "V1", "clip_a": "c1",
                             "clip_b": "c1", "duration": 1.0, "type": "cross_dissolve"}],
        }
        # 自引用转场不合法（同轨同片段 validate 会过但语义怪），迁移测试只验帧换算：
        v1["transitions"] = []
        with open(path, "w", encoding="utf-8") as f:
            json.dump(v1, f, ensure_ascii=False)

    def test_v1_to_v2(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "v1.json")
            self._write_v1(path)
            p = engine.load_project(path)
            self.assertEqual(p["version"], 2)
            self.assertEqual(p["_migrated_from"], 1)
            self.assertEqual((p["fps_num"], p["fps_den"]), (30, 1))
            c = p["tracks"][0]["clips"][0]
            # 1.0s→30f，0.5s→15f，3.5s→105f；时长 90f，工程末端 120f
            self.assertEqual((c["start_f"], c["in_f"], c["out_f"]), (30, 15, 105))
            self.assertEqual(engine.clip_dur_f(c), 90)
            self.assertEqual(engine.project_duration_f(p), 120)
            self.assertAlmostEqual(c["start"], 1.0)
            # S1 字幕轨补齐、媒体 duration_f 换算、默认 transform/keyframes
            self.assertTrue(any(t["id"] == "S1" and t["kind"] == "subtitle" for t in p["tracks"]))
            self.assertEqual(p["media"][0]["duration_f"], 300)
            self.assertIn("transform", c)
            self.assertEqual(c["keyframes"], {})
            self.assertGreaterEqual(p["revision"], 1)


class RevisionAndAtomicTest(unittest.TestCase):
    """② revision 乐观锁冲突；③ 原子写无 .tmp 残留。"""

    def test_revision_conflict(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "p.json")
            p = engine.new_project("t", 640, 360, 30)
            r1 = engine.save_project(p, path)
            a = engine.load_project(path)
            b = engine.load_project(path)
            self.assertEqual(a["_loaded_revision"], r1["revision"])
            engine.add_title(a, "A 的修改", 0, 2)
            r2 = engine.save_project(a, path)
            self.assertEqual(r2["revision"], r1["revision"] + 1)
            engine.add_title(b, "B 的修改", 0, 2)
            with self.assertRaises(engine.ConflictError):
                engine.save_project(b, path)
            # 冲突后文件仍是 A 的版本，可正常 load
            cur = engine.load_project(path)
            self.assertEqual(cur["revision"], r2["revision"])
            texts = [c.get("text") for t in cur["tracks"] for c in t["clips"]]
            self.assertIn("A 的修改", texts)
            self.assertNotIn("B 的修改", texts)

    def test_atomic_write_no_tmp(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sub", "p.json")
            p = engine.new_project("t", 640, 360, 30)
            engine.save_project(p, path)
            engine.save_project(p, path)  # 二次保存（覆盖路径同样原子）
            leftovers = [n for n in os.listdir(os.path.dirname(path))
                         if n.endswith(".tmp") or n.startswith(".canvaspr_")]
            self.assertEqual(leftovers, [])
            loaded = engine.load_project(path)
            self.assertEqual(loaded["version"], 2)
            self.assertEqual(loaded["revision"], p["revision"])


class KeyframeEvalTest(unittest.TestCase):
    """④ eval_keyframes：linear/ease_in/ease_out/ease_in_out/hold/边界。"""

    def _kfs(self, ease):
        return [{"f": 0, "v": 0.0, "ease": ease}, {"f": 100, "v": 100.0, "ease": "linear"}]

    def test_linear(self):
        kfs = self._kfs("linear")
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 50, 9), 50.0)
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 25, 9), 25.0)

    def test_ease_in(self):
        # u=0.5 → u²=0.25
        self.assertAlmostEqual(engine.eval_keyframes(self._kfs("ease_in"), 50, 9), 25.0)

    def test_ease_out(self):
        # u=0.5 → 1-(1-u)²=0.75
        self.assertAlmostEqual(engine.eval_keyframes(self._kfs("ease_out"), 50, 9), 75.0)

    def test_ease_in_out(self):
        # u=0.5 → smoothstep=0.5；u=0.25 → 0.15625
        kfs = self._kfs("ease_in_out")
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 50, 9), 50.0)
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 25, 9), 15.625)

    def test_hold(self):
        kfs = self._kfs("hold")
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 50, 9), 0.0)
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 99, 9), 0.0)
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 100, 9), 100.0)

    def test_boundaries_and_default(self):
        kfs = [{"f": 10, "v": 5.0, "ease": "linear"}, {"f": 20, "v": 15.0, "ease": "linear"}]
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 0, 9), 5.0)    # 首帧前取首值
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 10, 9), 5.0)
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 15, 9), 10.0)
        self.assertAlmostEqual(engine.eval_keyframes(kfs, 999, 9), 15.0)  # 末帧后取末值
        self.assertAlmostEqual(engine.eval_keyframes([], 50, 9), 9.0)     # 无关键帧取 default
        self.assertAlmostEqual(engine.eval_keyframes(None, 50, 3.5), 3.5)

    def test_set_keyframe_clamps_and_replaces(self):
        p = engine.new_project("t", 640, 360, 30)
        p["media"].append(video_media())
        c = engine.add_clip(p, "m1", "V1", 0, 0, 4)  # 120f
        engine.set_keyframe(p, c["id"], "opacity", 1.0, 0.3)
        engine.set_keyframe(p, c["id"], "opacity", 99.0, 1.0)  # 越界钳到末帧
        kfs = c["keyframes"]["opacity"]
        self.assertEqual([k["f"] for k in kfs], [30, 120])
        engine.set_keyframe(p, c["id"], "opacity", 1.0, 0.6)  # 同帧替换不重复
        self.assertEqual(len(c["keyframes"]["opacity"]), 2)
        self.assertAlmostEqual(engine.eval_keyframes(c["keyframes"]["opacity"], 30, 1), 0.6)


class ValidateTest(unittest.TestCase):
    """⑤ validate 拒绝：音频媒体进视频轨、越界关键帧、未知通道/缓动。"""

    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"].append(video_media())
        self.p["media"].append(audio_media())

    def test_audio_media_rejected_on_video_track(self):
        with self.assertRaises(ValueError):
            engine.add_clip(self.p, "ma1", "V1", 0, 0, 4)
        # 直构造非法工程，validate 同样拒绝
        t = engine.get_track(self.p, "V1")
        t["clips"].append({"id": "bad1", "media_id": "ma1", "track_id": "V1",
                           "start_f": 0, "in_f": 0, "out_f": 60, "speed": 1.0,
                           "volume": 1.0, "opacity": 1.0, "keyframes": {}})
        with self.assertRaises(ValueError):
            engine.validate_project(self.p)

    def test_out_of_range_keyframe_rejected(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 4)  # dur 120f
        c["keyframes"]["opacity"] = [{"f": 121, "v": 1.0, "ease": "linear"}]
        with self.assertRaises(ValueError):
            engine.validate_project(self.p)
        c["keyframes"]["opacity"] = [{"f": -1, "v": 1.0, "ease": "linear"}]
        with self.assertRaises(ValueError):
            engine.validate_project(self.p)

    def test_unknown_channel_and_ease_rejected(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 4)
        with self.assertRaises(ValueError):
            engine.set_keyframe(self.p, c["id"], "rotate", 1.0, 1.0)
        with self.assertRaises(ValueError):
            engine.set_keyframe(self.p, c["id"], "opacity", 1.0, 1.0, ease="bounce")
        c["keyframes"]["opacity"] = [{"f": 10, "v": 1.0, "ease": "bounce"}]
        with self.assertRaises(ValueError):
            engine.validate_project(self.p)

    def test_title_track_rejects_media_clip(self):
        t = engine.get_track(self.p, "T1")
        t["clips"].append({"id": "bad2", "media_id": "m1", "track_id": "T1",
                           "start_f": 0, "in_f": 0, "out_f": 60, "speed": 1.0,
                           "volume": 1.0, "opacity": 1.0, "keyframes": {}})
        with self.assertRaises(ValueError):
            engine.validate_project(self.p)


class SubtitleParseTest(unittest.TestCase):
    """⑥ SRT 与 ASS 解析（中文文本、时间正确）+ 导入/导出往返。"""

    SRT = ("1\n00:00:00,500 --> 00:00:02,000\n第一条中文测试字幕\n\n"
           "2\n00:00:02,500 --> 00:00:03,800\n第二条字幕在这里\n\n"
           "3\n00:01:00,000 --> 00:01:02,250\n第三条跨分钟\n")

    ASS = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 640\nPlayResY: 360\n\n"
           "[V4+ Styles]\nFormat: Name, Fontname, Fontsize\nStyle: Default,Sans,28\n\n"
           "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
           "Dialogue: 0,0:00:00.50,0:00:02.00,Default,,0,0,0,,{\\an2}你好，世界\n"
           "Dialogue: 0,0:00:02.50,0:00:03.80,Default,,0,0,0,,第二行\\N换行文本\n")

    def _write(self, d, name, text):
        path = os.path.join(d, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_srt_parse(self):
        with tempfile.TemporaryDirectory() as d:
            entries = engine.parse_subtitle_file(self._write(d, "t.srt", self.SRT))
            self.assertEqual(len(entries), 3)
            self.assertEqual(entries[0]["text"], "第一条中文测试字幕")
            self.assertAlmostEqual(entries[0]["start"], 0.5)
            self.assertAlmostEqual(entries[0]["end"], 2.0)
            self.assertEqual(entries[1]["text"], "第二条字幕在这里")
            self.assertAlmostEqual(entries[2]["start"], 60.0)
            self.assertAlmostEqual(entries[2]["end"], 62.25)

    def test_ass_parse(self):
        with tempfile.TemporaryDirectory() as d:
            entries = engine.parse_subtitle_file(self._write(d, "t.ass", self.ASS))
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[0]["text"], "你好，世界")  # {\an2} 覆盖标签已剥
            self.assertAlmostEqual(entries[0]["start"], 0.5)
            self.assertAlmostEqual(entries[0]["end"], 2.0)
            self.assertEqual(entries[1]["text"], "第二行\n换行文本")
            self.assertAlmostEqual(entries[1]["end"], 3.8)

    def test_import_export_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = engine.new_project("t", 640, 360, 30)
            r = engine.import_subtitles(p, self._write(d, "t.srt", self.SRT))
            self.assertEqual(r["imported"], 3)
            s1 = next(t for t in p["tracks"] if t["kind"] == "subtitle")
            self.assertEqual(len(s1["clips"]), 3)
            # 首条：start 0.5s→15f，时长 1.5s→45f
            self.assertEqual((s1["clips"][0]["start_f"], s1["clips"][0]["out_f"]), (15, 45))
            out = os.path.join(d, "out.srt")
            ex = engine.export_srt(p, out)
            self.assertEqual(ex["entries"], 3)
            back = engine.parse_subtitle_file(out)
            self.assertEqual([e["text"] for e in back],
                             ["第一条中文测试字幕", "第二条字幕在这里", "第三条跨分钟"])
            self.assertAlmostEqual(back[0]["start"], 0.5)
            # 帧量化：2.25s@30fps=67.5f→68f，末端 62.267s（容差一帧）
            self.assertAlmostEqual(back[2]["end"], 62.25, delta=0.04)


class PatchTest(unittest.TestCase):
    """⑦ patch ops 批量应用，一次撤销全回滚。"""

    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"].append(video_media())
        self.c = engine.add_clip(self.p, "m1", "V1", 0, 0, 5)

    def test_batch_and_single_undo(self):
        depth_before = len(self.p["_undo"])
        ops = [
            {"op": "set", "id": self.c["id"], "opacity": 0.4},
            {"op": "set_keyframe", "id": self.c["id"], "channel": "x",
             "at": 2.0, "value": 0.45, "ease": "linear"},
            {"op": "set_transform", "id": self.c["id"], "scale": 0.5},
            {"op": "add_title", "text": "补丁标题", "start": 0.5, "duration": 2},
        ]
        r = engine.apply_patch(self.p, ops)
        self.assertEqual(r["applied"], 4)
        self.assertEqual(len(self.p["_undo"]), depth_before + 1)  # 只多一个撤销步
        _, c = engine.find_clip(self.p, self.c["id"])
        self.assertAlmostEqual(c["opacity"], 0.4)
        self.assertAlmostEqual(c["transform"]["scale"], 0.5)
        self.assertEqual(len(c["keyframes"]["x"]), 1)
        self.assertEqual(engine.project_info(self.p)["clip_count"], 2)
        engine.undo(self.p)  # 一次撤销全回滚
        _, c = engine.find_clip(self.p, self.c["id"])
        self.assertAlmostEqual(c["opacity"], 1.0)
        self.assertAlmostEqual(c["transform"]["scale"], 1.0)
        self.assertEqual(c.get("keyframes") or {}, {})
        self.assertEqual(engine.project_info(self.p)["clip_count"], 1)

    def test_patch_revision_conflict(self):
        self.p["_loaded_revision"] = 7
        with self.assertRaises(engine.ConflictError):
            engine.apply_patch(self.p, [{"op": "add_title", "text": "x"}], expected_revision=999)
        r = engine.apply_patch(self.p, [{"op": "add_title", "text": "x"}], expected_revision=7)
        self.assertEqual(r["applied"], 1)

    def test_patch_failure_rolls_back(self):
        ops = [
            {"op": "set", "id": self.c["id"], "opacity": 0.4},
            {"op": "set", "id": "c_nonexistent", "opacity": 0.1},
        ]
        with self.assertRaises(ValueError):
            engine.apply_patch(self.p, ops)
        _, c = engine.find_clip(self.p, self.c["id"])
        self.assertAlmostEqual(c["opacity"], 1.0)  # 前一 op 已回滚


class CompactTest(unittest.TestCase):
    """⑧ compact_summary 结构。"""

    def test_compact_structure(self):
        p = engine.new_project("紧凑工程", 640, 360, 30)
        p["media"].append(video_media())
        c = engine.add_clip(p, "m1", "V1", 0, 0, 4)
        engine.set_keyframe(p, c["id"], "opacity", 0, 0.2)
        engine.set_keyframe(p, c["id"], "opacity", 2.0, 1.0)
        engine.add_title(p, "这是一个超过二十个字的标题文本用来验证截断行为", 1, 2)
        s = engine.compact_summary(p)
        self.assertEqual(s["name"], "紧凑工程")
        self.assertEqual(s["version"], 2)
        self.assertEqual(s["fps"], "30/1")
        self.assertEqual((s["width"], s["height"]), (640, 360))
        self.assertEqual(s["duration_f"], 120)
        self.assertAlmostEqual(s["duration_s"], 4.0)
        self.assertEqual(s["media"][0]["id"], "m1")
        self.assertEqual(s["media"][0]["kind"], "video")
        self.assertFalse(s["media"][0]["proxy"])
        v1 = next(t for t in s["tracks"] if t["id"] == "V1")
        self.assertEqual(v1["kind"], "video")
        self.assertEqual(v1["clips"][0]["id"], c["id"])
        self.assertEqual(v1["clips"][0]["dur_f"], 120)
        self.assertEqual(v1["clips"][0]["kf"], {"opacity": 2})
        t1 = next(t for t in s["tracks"] if t["id"] == "T1")
        self.assertLessEqual(len(t1["clips"][0]["text"]), 20)  # 文本截断 20 字
        self.assertEqual(s["transitions"], [])
        json.dumps(s, ensure_ascii=False)  # 可 JSON 序列化


class SplitKeyframeTest(unittest.TestCase):
    """⑨ split 后关键帧分段保留（左保前段、右重基、边界帧双保）。"""

    def test_split_keyframe_segments(self):
        p = engine.new_project("t", 640, 360, 30)
        p["media"].append(video_media())
        c = engine.add_clip(p, "m1", "V1", 0, 0, 6)  # 180f
        engine.set_keyframe(p, c["id"], "opacity", 1.0, 0.2)   # f30
        engine.set_keyframe(p, c["id"], "opacity", 3.0, 0.5)   # f90（分割点）
        engine.set_keyframe(p, c["id"], "opacity", 5.0, 0.9)   # f150
        r = engine.split_clip(p, c["id"], 3.0)
        left, right = r["left"], r["right"]
        self.assertEqual([k["f"] for k in left["keyframes"]["opacity"]], [30, 90])
        # 右段重基：90→0、150→60；值与缓动保留
        self.assertEqual([k["f"] for k in right["keyframes"]["opacity"]], [0, 60])
        self.assertAlmostEqual(right["keyframes"]["opacity"][0]["v"], 0.5)
        self.assertAlmostEqual(right["keyframes"]["opacity"][1]["v"], 0.9)
        # 分段求值连续：左末帧=右首帧=0.5
        self.assertAlmostEqual(engine.eval_keyframes(left["keyframes"]["opacity"], 90, 1), 0.5)
        self.assertAlmostEqual(engine.eval_keyframes(right["keyframes"]["opacity"], 0, 1), 0.5)
        engine.validate_project(p)

    def test_split_without_keyframes(self):
        p = engine.new_project("t", 640, 360, 30)
        p["media"].append(video_media())
        c = engine.add_clip(p, "m1", "V1", 0, 0, 6)
        r = engine.split_clip(p, c["id"], 2.0)
        self.assertEqual(r["left"]["keyframes"], {})
        self.assertEqual(r["right"]["keyframes"], {})
        self.assertEqual(engine.clip_dur_f(r["left"]) + engine.clip_dur_f(r["right"]), 180)


class TransformTrackTest(unittest.TestCase):
    """补充：set_transform 钳位、轨道音量。"""

    def test_transform_and_track_volume(self):
        p = engine.new_project("t", 640, 360, 30)
        p["media"].append(video_media())
        c = engine.add_clip(p, "m1", "V1", 0, 0, 4)
        engine.set_transform(p, c["id"], x=0.25, y=-0.1, scale=0.01, crop=2.0)
        tr = c["transform"]
        self.assertAlmostEqual(tr["x"], 0.25)
        self.assertAlmostEqual(tr["scale"], 0.05)  # 下限钳位
        self.assertAlmostEqual(tr["crop"], 0.9)    # 上限钳位
        r = engine.set_track_volume(p, "A1", 0.5)
        self.assertAlmostEqual(r["volume"], 0.5)
        self.assertAlmostEqual(engine.get_track(p, "A1")["volume"], 0.5)


class V03ExportFixTest(unittest.TestCase):
    """v0.3: ffmpeg 9.1 兼容、Windows 路径/字体、中文错误、工具探测。"""

    def test_esc_filter_path_windows(self):
        self.assertEqual(engine.esc_filter_path(r"C:\Users\Test User\subs.ass"),
                         r"C\:/Users/Test User/subs.ass")
        self.assertEqual(engine.esc_filter_path("/usr/share/fonts/x.ttf"),
                         "/usr/share/fonts/x.ttf")

    def test_font_family_name(self):
        self.assertEqual(engine.font_family_name(r"C:\Windows\Fonts\msyh.ttc"), "Microsoft YaHei")
        self.assertEqual(engine.font_family_name("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
                         "Noto Sans CJK SC")

    def test_filtergraph_args_no_script_option(self):
        args = engine._filtergraph_args("[0:v]null[v]", "/tmp")
        self.assertEqual(args[0], "-filter_complex")
        long_args = engine._filtergraph_args("x" * 30000, "/tmp")
        self.assertIn(long_args[0], ("-/filter_complex", "-filter_complex_script"))

    def test_clip_chain_pads_to_canvas_before_eq(self):
        p = engine.new_project("t", 640, 360, 30)
        p["media"].append(video_media())
        c = engine.add_clip(p, "m1", "V1", 0, 0, 3)
        engine.set_keyframe(p, c["id"], "scale", 0, 0.5)
        engine.set_keyframe(p, c["id"], "scale", 3, 1.0)
        chain = engine._clip_video_chain(p, c, 0, p["media"][0], "s0")
        self.assertIn("pad=640:360", chain)
        self.assertLess(chain.index("pad=640:360"), chain.index("eq="))
        self.assertIn("eval=frame", chain)

    def test_translate_ffmpeg_error_chinese(self):
        reason, key = engine.translate_ffmpeg_error(
            "Unrecognized option 'filter_complex_script'.", "导出")
        self.assertIn("不兼容", reason)
        self.assertIn("filter_complex_script", key)
        reason, _ = engine.translate_ffmpeg_error("No space left on device", "导出")
        self.assertIn("磁盘", reason)

    def test_tool_missing_chinese_guidance(self):
        orig = engine.find_tool
        engine.find_tool = lambda n: None
        try:
            with self.assertRaises(engine.ToolMissingError) as cm:
                engine.require_ffmpeg()
            self.assertIn("winget install Gyan.FFmpeg", str(cm.exception))
            self.assertNotIn("WinError", str(cm.exception))
        finally:
            engine.find_tool = orig


class V03AITest(unittest.TestCase):
    """v0.3: 本地 AI 接入（选模型/手动不覆盖/配置容错）。"""

    def setUp(self):
        import ai as ai_mod
        self.ai = ai_mod
        fd, self.cfg_path = tempfile.mkstemp(suffix=".json")
        os.close(fd); os.remove(self.cfg_path)
        os.environ["CANVASPR_AI_CONFIG"] = self.cfg_path

    def tearDown(self):
        os.environ.pop("CANVASPR_AI_CONFIG", None)
        if os.path.exists(self.cfg_path):
            os.remove(self.cfg_path)

    def test_pick_model_prefers_text_qwen(self):
        self.assertEqual(self.ai.pick_model(["qwen2.5-coder:7b", "qwen2.5:7b"]), "qwen2.5:7b")
        self.assertEqual(self.ai.pick_model(["qwen2.5-coder:7b"]), "qwen2.5-coder:7b")
        self.assertEqual(self.ai.pick_model([]), "")

    def test_manual_model_not_overwritten(self):
        self.ai.update_settings({"model": "qwen2.5-coder:7b"})
        orig = self.ai._http_json
        self.ai._http_json = lambda url, payload=None, timeout=5, headers=None: {
            "models": [{"name": "qwen2.5:7b"}, {"name": "qwen2.5-coder:7b"}]}
        try:
            st = self.ai.probe()
        finally:
            self.ai._http_json = orig
        self.assertEqual(st["model"], "qwen2.5-coder:7b")
        self.assertEqual(st["state"], "on")

    def test_auto_select_and_bom_config(self):
        with open(self.cfg_path, "wb") as f:
            f.write(b"\xef\xbb\xbf" + json.dumps({"enabled": True}).encode())
        cfg, err = self.ai.load_config()
        self.assertIsNone(err)
        orig = self.ai._http_json
        self.ai._http_json = lambda url, payload=None, timeout=5, headers=None: {
            "models": [{"name": "qwen2.5-coder:7b"}, {"name": "qwen2.5:7b"}]}
        try:
            st = self.ai.probe(cfg)
        finally:
            self.ai._http_json = orig
        self.assertEqual(st["model"], "qwen2.5:7b")
        self.assertEqual(st["state"], "on")

    def test_unreachable_guide(self):
        orig = self.ai._http_json
        def boom(url, payload=None, timeout=5, headers=None):
            raise OSError("refused")
        self.ai._http_json = boom
        try:
            st = self.ai.probe()
        finally:
            self.ai._http_json = orig
        self.assertEqual(st["state"], "unreachable")
        self.assertIn("OLLAMA_ORIGINS", st["guide"]["origins_text"])
        self.assertEqual(st["guide"]["pull_command"], "ollama pull qwen2.5:7b")


class V031TenRoundTest(unittest.TestCase):
    """2026-12-14 十轮 bug 测试回归（R2/R3/R5/R6/R7/R9）。"""
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"] = [video_media("m1"), video_media("m2")]
    def clips(self):
        return [c for t in self.p["tracks"] for c in t["clips"]]
    def test_negative_start_no_residue(self):
        with self.assertRaises(ValueError):
            engine.add_clip(self.p, "m1", "V1", start=-2)
        self.assertEqual(len(self.clips()), 0)
    def test_same_track_overlap_rejected(self):
        engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        with self.assertRaises(ValueError):
            engine.add_clip(self.p, "m2", "V1", 1, 0, 3)
        self.assertEqual(len(self.clips()), 1)
    def test_speed_bounds_and_clamps(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        for v in (0, -1, 100):
            with self.assertRaises(ValueError):
                engine.set_clip(self.p, c["id"], speed=v)
        engine.set_clip(self.p, c["id"], volume=-5, opacity=7)
        _, c2 = engine.find_clip(self.p, c["id"])
        self.assertEqual((c2["volume"], c2["opacity"]), (0, 1))
    def test_trim_negative_in_rejected_intact(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        with self.assertRaises(ValueError):
            engine.trim_clip(self.p, c["id"], in_point=-1)
        self.assertEqual(engine.find_clip(self.p, c["id"])[1]["in_f"], 0)
    def test_transition_adjacency_and_double(self):
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        b = engine.add_clip(self.p, "m2", "V1", 10, 0, 3)
        with self.assertRaises(ValueError):
            engine.add_transition(self.p, a["id"], b["id"], 1.0)
        engine.move_clip(self.p, b["id"], 3)
        engine.add_transition(self.p, a["id"], b["id"], 1.0)
        self.assertEqual(engine.find_clip(self.p, b["id"])[1]["start_f"], 60)
        with self.assertRaises(ValueError):
            engine.add_transition(self.p, a["id"], b["id"], 0.5)
        with self.assertRaises(ValueError):
            engine.split_clip(self.p, a["id"], 2.5)
    def test_fade_transition_overlaps(self):
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        b = engine.add_clip(self.p, "m2", "V1", 2, 0, 2)
        engine.add_transition(self.p, a["id"], b["id"], 0.5, "fade")
        self.assertEqual(engine.project_duration_f(self.p), 105)
    def test_title_bounds(self):
        with self.assertRaises(ValueError):
            engine.add_title(self.p, "x", start=-1)
        with self.assertRaises(ValueError):
            engine.add_title(self.p, "x", duration=0)
        with self.assertRaises(ValueError):
            engine.add_title(self.p, "x", color="white:box=0")
        c = engine.add_title(self.p, "x", fontsize=10000)
        self.assertEqual(c["fontsize"], 200)
    def test_waveform_proxy_bounds(self):
        with self.assertRaises(ValueError):
            engine.waveform(self.p, "m1", buckets=0)
        with self.assertRaises(ValueError):
            engine.make_proxy(self.p, "m1", height=0)
    def test_snapshot_excludes_history(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        for i in range(10):
            engine.set_clip(self.p, c["id"], volume=0.5 + i * 0.01)
        for snap in self.p["_undo"]:
            self.assertNotIn("_undo", snap)
    def test_future_version_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "v99.json")
            with open(f, "w") as fh:
                json.dump({"app": "CanvasPR", "version": 99, "tracks": []}, fh)
            with self.assertRaises(ValueError):
                engine.load_project(f)


class V032OverloadTest(unittest.TestCase):
    """超负荷测试回归：快照别名、历史预算、patch 延迟校验、保存锁。"""
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"] = [{"id": "m1", "path": "/nonexistent/a.mp4", "name": "a.mp4",
                            "kind": "video", "duration": 60.0, "duration_f": 1800,
                            "width": 640, "height": 360, "has_video": True,
                            "has_audio": True, "video_codec": "h264", "audio_codec": "aac"}]
    def test_snapshot_keyframes_not_aliased(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        engine.set_keyframe(self.p, c["id"], "x", 1.0, 0.5)
        engine.undo(self.p)
        _, c2 = engine.find_clip(self.p, c["id"])
        self.assertEqual(c2.get("keyframes") or {}, {})
    def test_history_cap_scales_down(self):
        for i in range(300):
            engine.add_clip(self.p, "m1", "V1", i * 0.1, 0, 0.1)
        self.assertLessEqual(len(self.p["_undo"]), engine._history_cap(self.p))
        self.assertLess(engine._history_cap({"tracks": [{"clips": [{}] * 5000}]}), 100)
    def test_patch_overlap_rejected_and_rolled_back(self):
        with self.assertRaises(ValueError):
            engine.apply_patch(self.p, [
                {"op": "add_clip", "media": "m1", "track": "V1", "start": 0, "in": 0, "out": 2},
                {"op": "add_clip", "media": "m1", "track": "V1", "start": 1, "in": 0, "out": 2}])
        self.assertEqual(engine._total_clips(self.p), 0)
    def test_simultaneous_save_one_winner(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.json")
            engine.add_clip(self.p, "m1", "V1", 0, 0, 1)
            engine.save_project(self.p, f)
            for rnd in range(5):
                a = engine.load_project(f); b = engine.load_project(f)
                engine.add_title(a, f"A{rnd}", 10 + rnd, 0.5)
                engine.add_title(b, f"B{rnd}", 10 + rnd, 0.5)
                res = []
                def wr(pp):
                    try: engine.save_project(pp, f); res.append("win")
                    except engine.ConflictError: res.append("conflict")
                ts = [threading.Thread(target=wr, args=(x,)) for x in (a, b)]
                for t in ts: t.start()
                for t in ts: t.join()
                self.assertEqual(sorted(res), ["conflict", "win"])
            engine.load_project(f)  # file still valid
    def test_persisted_history_budget(self):
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.json")
            for i in range(400):
                engine.add_clip(self.p, "m1", "V1", i * 0.1, 0, 0.1)
            engine.save_project(self.p, f)
            with open(f, encoding="utf-8") as fh:
                disk = json.load(fh)
            self.assertLessEqual(len(disk["_undo"]), 25)
            self.assertNotIn("_loaded_revision", disk)

    def test_chunk_boundaries_and_subproject(self):
        for i in range(200):
            engine.add_clip(self.p, "m1", "V1", i * 0.5, 0, 0.5)
        bounds = engine._chunk_boundaries(self.p)
        self.assertEqual(bounds[0], 0)
        self.assertEqual(bounds[-1], engine.project_duration_f(self.p))
        self.assertGreaterEqual(len(bounds), 3)
        q = engine._subproject(self.p, bounds[0], bounds[1])
        self.assertEqual(engine._total_clips(q), 120)
        self.assertEqual(engine.project_duration_f(q), bounds[1] - bounds[0])

class DeepTestRegression(unittest.TestCase):
    """v0.4.1 深度/超极限台账回归（A/B/C/D）。"""
    def setUp(self):
        self.p = engine.new_project("回归", 320, 180, 30)
        self.p["media"] = [video_media("m1", 30.0), audio_media("ma1", 30.0)]

    def test_ripple_delete_transition_partner_not_negative(self):  # A-1
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        b = engine.add_clip(self.p, "m1", "V1", 2, 2, 4)
        engine.add_transition(self.p, a["id"], b["id"], 0.5)
        engine.remove_clip(self.p, a["id"], ripple=True)
        v1 = [t for t in self.p["tracks"] if t["id"] == "V1"][0]
        self.assertEqual(v1["clips"][0]["start_f"], 0)
        engine.validate_project(self.p)

    def test_tiny_title_not_poison(self):  # A-2
        c = engine.add_title(self.p, "极短", 0, 0.01)
        self.assertGreaterEqual(c["out_f"], 1)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.json")
            engine.save_project(self.p, f)
            engine.load_project(f)

    def test_empty_title_and_huge_duration_rejected(self):  # A-22/C
        with self.assertRaises(ValueError):
            engine.add_title(self.p, "  ", 0, 1)
        with self.assertRaises(ValueError):
            engine.add_title(self.p, "超长", 0, 1_000_000)
        with self.assertRaises(ValueError):
            engine.add_title(self.p, {"x": 1}, 0, 1)

    def test_kf_nan_keeps_old_keyframe(self):  # A-8
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        engine.set_keyframe(self.p, a["id"], "opacity", 0, 0.5)
        with self.assertRaises(ValueError):
            engine.set_keyframe(self.p, a["id"], "opacity", 0, None)
        _, c = engine.find_clip(self.p, a["id"])
        self.assertEqual(len(c["keyframes"]["opacity"]), 1)

    def test_set_clip_color_on_title_chinese(self):  # A-9
        t = engine.add_title(self.p, "标题", 0, 2)
        with self.assertRaises(ValueError):
            engine.set_clip(self.p, t["id"], brightness=0.5)

    def test_failed_trim_keeps_history(self):  # A-21
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        depth = len(self.p["_undo"])
        with self.assertRaises(ValueError):
            engine.trim_clip(self.p, a["id"], in_point=float("nan"))
        self.assertEqual(len(self.p["_undo"]), depth)

    def test_transition_same_clip_rejected(self):  # C high
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        with self.assertRaises(ValueError):
            engine.add_transition(self.p, a["id"], a["id"], 0.5)

    def test_nan_inf_time_rejected_chinese(self):  # C
        for bad in (float("nan"), float("inf"), 1e308):
            with self.assertRaises(ValueError):
                engine.add_clip(self.p, "m1", "V1", bad, 0, 1)

    def test_tampered_project_sanitized(self):  # C tamper wall
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        b = engine.add_clip(self.p, "m1", "V1", 2, 2, 4)
        engine.add_transition(self.p, a["id"], b["id"], 0.5)
        t = engine.add_title(self.p, "标题", 0, 2)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.json")
            engine.save_project(self.p, f)
            disk = json.load(open(f, encoding="utf-8"))
            disk["width"] = 99999; disk["name"] = {"x": 1}; disk["revision"] = "x"
            disk["transitions"][0]["clip_b"] = disk["transitions"][0]["clip_a"]
            for tr in disk["tracks"]:
                for c in tr["clips"]:
                    if c["id"] == t["id"]:
                        c["id"] = "../../evil"; c["color"] = "white,negate"
                    c["speed"] = float("nan")
            json.dump(disk, open(f, "w", encoding="utf-8"))
            q = engine.load_project(f)
            self.assertLessEqual(q["width"], 7680)
            self.assertEqual(q["transitions"], [])  # a=b dropped, no hang
            titles = [c for tr in q["tracks"] if tr["kind"] == "title" for c in tr["clips"]]
            self.assertEqual(titles[0]["color"], "white")

    def test_subtitle_encodings_and_bad_lines(self):  # C subs
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "s.srt")
            body = ("1\n00:00:00,000 --> 00:00:01,000 X1:10 X2:600\n你好世界\n\n"
                    "2\nxx --> yy\n坏行\n\n3\n00:00:02,000 --> 00:00:03,000\n第二条\n")
            open(f, "wb").write(body.encode("gbk"))
            entries = engine.parse_subtitle_file(f)
            self.assertEqual([e["text"] for e in entries], ["你好世界", "第二条"])
            open(f, "wb").write(body.encode("utf-16"))
            self.assertEqual(len(engine.parse_subtitle_file(f)), 2)

    def test_srt_roundtrip_no_forged_entries(self):  # C subs
        engine.add_subtitle(self.p, "正常\n\n99\n00:00:05,000 --> 00:00:06,000\n伪造", 0, 2)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "o.srt")
            engine.export_srt(self.p, f)
            self.assertEqual(len(engine.parse_subtitle_file(f)), 1)

    def test_patch_bad_ops_chinese(self):  # C patch
        with self.assertRaises(ValueError):
            engine.apply_patch(self.p, [None])
        with self.assertRaises(ValueError):
            engine.apply_patch(self.p, [{"op": "add_clip"}])

    def test_chunk_boundaries_4k_and_transition_chain(self):  # D-1/D-2
        p = engine.new_project("4k", 3840, 2160, 30)
        p["media"] = [video_media("m1", 60.0)]
        engine.add_clip(p, "m1", "V1", 0, 0, 10)
        engine.add_clip(p, "m1", "V1", 10, 10, 20)
        bounds = engine._chunk_boundaries(p)
        self.assertIsNotNone(bounds)
        self.assertGreaterEqual(len(bounds), 3)
        # transition chain at small size still chunks by time
        q = engine.new_project("链", 320, 180, 30)
        q["media"] = [video_media("m1", 600.0)]
        prev = None; cursor = 0.0
        for i in range(60):
            c = engine.add_clip(q, "m1", "V1", cursor, 0, 2)
            if prev:
                engine.add_transition(q, prev["id"], c["id"], 0.2)
            _, pc = engine.find_clip(q, c["id"])
            cursor = engine.clip_end(q, pc); prev = c
        self.assertIsNotNone(engine._chunk_boundaries(q))

    def test_wrap_text_long_cjk(self):  # B-7
        lines = engine._wrap_text("字" * 200, 280, 28)
        self.assertGreater(len(lines), 5)
        self.assertTrue(all(len(x) * 28 <= 280 for x in lines))


class V042TransitionGapTest(unittest.TestCase):
    """v0.4.2 ① remove_transition 几何恢复 + ripple_close_gaps 保转场。"""
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"] = [video_media("m1", 30.0)]
    def test_remove_transition_by_id_restores_geometry(self):
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        b = engine.add_clip(self.p, "m1", "V1", 3, 3, 6)
        c = engine.add_clip(self.p, "m1", "V1", 6, 6, 9)
        tr = engine.add_transition(self.p, a["id"], b["id"], 1.0)
        self.assertEqual((b["start_f"], c["start_f"]), (60, 150))
        r = engine.remove_transition(self.p, tr["id"])
        self.assertEqual(r["shifted"], 2)
        self.assertEqual((b["start_f"], c["start_f"]), (90, 180))  # 精确逆转左移
        self.assertEqual(self.p["transitions"], [])
        engine.validate_project(self.p)
        engine.undo(self.p)  # 一次撤销恢复转场+几何
        self.assertEqual(len(self.p["transitions"]), 1)
        self.assertEqual(engine.find_clip(self.p, b["id"])[1]["start_f"], 60)
    def test_remove_transition_by_clip_a_and_missing(self):
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        b = engine.add_clip(self.p, "m1", "V1", 3, 3, 6)
        engine.add_transition(self.p, a["id"], b["id"], 0.5, "fade")
        engine.remove_transition(self.p, a["id"])
        self.assertEqual(b["start_f"], 90)
        with self.assertRaises(ValueError):
            engine.remove_transition(self.p, "x_nope")
    def test_close_gaps_keeps_transition_overlap_and_anchor(self):
        a = engine.add_clip(self.p, "m1", "V1", 2, 0, 3)    # 首片段锚点 60f
        b = engine.add_clip(self.p, "m1", "V1", 8, 3, 6)
        c = engine.add_clip(self.p, "m1", "V1", 11, 6, 9)
        engine.add_transition(self.p, b["id"], c["id"], 1.0)  # c 左移至 300f
        r = engine.ripple_close_gaps(self.p, "V1")
        # a 锚点不动；b 贴 a 尾 150f；c 按转场重叠贴 b：150+90-30=210f
        self.assertEqual((a["start_f"], b["start_f"], c["start_f"]), (60, 150, 210))
        self.assertEqual(r["moved_count"], 2)
        engine.validate_project(self.p)
        depth = len(self.p["_undo"])
        r2 = engine.ripple_close_gaps(self.p, "V1")  # 已贴紧：无空隙不落撤销步
        self.assertEqual(r2["moved_count"], 0)
        self.assertEqual(len(self.p["_undo"]), depth)
    def test_close_gaps_rejects_title_track(self):
        with self.assertRaises(ValueError):
            engine.ripple_close_gaps(self.p, "T1")


class V042SplitAudioTest(unittest.TestCase):
    """v0.4.2 ② split_audio。"""
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"] = [video_media("m1", 30.0),
                           {**video_media("m2", 30.0), "has_audio": False}]
    def test_split_audio_success_one_undo(self):
        c = engine.add_clip(self.p, "m1", "V1", 1, 2, 5)
        engine.set_keyframe(self.p, c["id"], "volume", 0, 0.5)
        depth = len(self.p["_undo"])
        r = engine.split_audio(self.p, c["id"])
        self.assertEqual(len(self.p["_undo"]), depth + 1)
        nc = r["clip"]
        self.assertEqual((r["track_id"], nc["start_f"], nc["in_f"], nc["out_f"]),
                         ("A1", 30, 60, 150))
        _, src = engine.find_clip(self.p, c["id"])
        self.assertEqual(src["volume"], 0.0)
        self.assertNotIn("volume", src.get("keyframes") or {})  # kf 移交，不双份渲染
        self.assertEqual(len(nc["keyframes"]["volume"]), 1)
        engine.validate_project(self.p)
        engine.undo(self.p)
        self.assertEqual(engine.project_info(self.p)["clip_count"], 1)
        self.assertEqual(engine.find_clip(self.p, c["id"])[1]["volume"], 1.0)
    def test_split_audio_refusals_chinese(self):
        silent = engine.add_clip(self.p, "m2", "V1", 0, 0, 3)
        with self.assertRaises(ValueError) as cm:
            engine.split_audio(self.p, silent["id"])
        self.assertIn("没有音频流", str(cm.exception))
        c = engine.add_clip(self.p, "m1", "V1", 3, 0, 6)
        engine.split_audio(self.p, c["id"])
        with self.assertRaises(ValueError) as cm:  # 已分离不重复
            engine.split_audio(self.p, c["id"])
        self.assertIn("已分离", str(cm.exception))
    def test_split_audio_no_free_track(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        engine.add_clip(self.p, "m1", "A1", 0, 5, 8)
        engine.add_clip(self.p, "m1", "A2", 1, 5, 8)
        with self.assertRaises(ValueError) as cm:
            engine.split_audio(self.p, c["id"])
        self.assertIn("没有空闲音频轨", str(cm.exception))
        self.assertEqual(engine.find_clip(self.p, c["id"])[1]["volume"], 1.0)  # 未静音残留


class V042FxFieldTest(unittest.TestCase):
    """v0.4.2 ③ reverse/flip/rotate 字段、清洗、拒绝、分割映射。"""
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"] = [video_media("m1", 120.0),
                           {"id": "mi", "path": "/nonexistent/a.png", "name": "a.png",
                            "kind": "image", "duration": 4.0, "width": 64, "height": 64,
                            "has_video": True, "has_audio": False,
                            "video_codec": "png", "audio_codec": ""}]
    def test_set_clip_fx_and_rejects(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        self.assertEqual((c["reverse"], c["flip_h"], c["rotate"]), (False, False, 0))
        engine.set_clip(self.p, c["id"], reverse=True, flip_h=True, rotate=90)
        _, c = engine.find_clip(self.p, c["id"])
        self.assertEqual((c["reverse"], c["flip_h"], c["rotate"]), (True, True, 90))
        engine.set_clip(self.p, c["id"], rotate=-90)  # 归一化 270
        self.assertEqual(engine.find_clip(self.p, c["id"])[1]["rotate"], 270)
        with self.assertRaises(ValueError):
            engine.set_clip(self.p, c["id"], rotate=45)
        with self.assertRaises(ValueError):
            engine.set_clip(self.p, c["id"], reverse="yes")
        img = engine.add_clip(self.p, "mi", "V2", 0, 0, 3)
        with self.assertRaises(ValueError):
            engine.set_clip(self.p, img["id"], reverse=True)
        engine.set_clip(self.p, img["id"], flip_v=True, rotate=180)  # 图片可镜像旋转
        aud = engine.add_clip(self.p, "m1", "A1", 0, 0, 3)
        with self.assertRaises(ValueError):
            engine.set_clip(self.p, aud["id"], flip_h=True)
        engine.set_clip(self.p, aud["id"], reverse=True)  # 音频可倒放
    def test_reverse_over_30s_rejected(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 40)
        with self.assertRaises(ValueError) as cm:
            engine.set_clip(self.p, c["id"], reverse=True)
        self.assertIn("30", str(cm.exception))
        self.assertFalse(engine.find_clip(self.p, c["id"])[1]["reverse"])
    def test_sanitize_fx_tamper(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.json")
            engine.save_project(self.p, f)
            disk = json.load(open(f, encoding="utf-8"))
            for tr in disk["tracks"]:
                for cc in tr["clips"]:
                    cc["reverse"] = "false"; cc["flip_h"] = 1; cc["rotate"] = 45
            json.dump(disk, open(f, "w", encoding="utf-8"))
            q = engine.load_project(f)
            qc = engine.find_clip(q, c["id"])[1]
            self.assertEqual((qc["reverse"], qc["flip_h"], qc["rotate"]), (False, True, 0))
    def test_split_reverse_mirrors_source_ranges(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 6)
        engine.set_clip(self.p, c["id"], reverse=True)
        r = engine.split_clip(self.p, c["id"], 2.0)
        # 左段(时间线0-2)对应源尾 4-6，右段对应源头 0-4，两段均倒放
        self.assertEqual((r["left"]["in_f"], r["left"]["out_f"]), (120, 180))
        self.assertEqual((r["right"]["in_f"], r["right"]["out_f"]), (0, 120))
        self.assertTrue(r["left"]["reverse"] and r["right"]["reverse"])


class V042MarkerTest(unittest.TestCase):
    """v0.4.2 ④ markers + 旧工程兼容。"""
    def test_add_update_remove_list(self):
        p = engine.new_project("t", 640, 360, 30)
        engine.add_marker(p, 2.0, "副歌")
        engine.add_marker(p, 0.5, " intro ")
        r = engine.add_marker(p, 2.0, "副歌入")  # 同帧更新不重复
        self.assertTrue(r["updated"])
        self.assertEqual([(m["f"], m["label"]) for m in engine.list_markers(p)],
                         [(15, " intro "), (60, "副歌入")])
        engine.remove_marker(p, f=15)
        self.assertEqual([m["f"] for m in engine.list_markers(p)], [60])
        with self.assertRaises(ValueError):
            engine.remove_marker(p, 9.0)
        engine.undo(p)  # 删标记可撤销
        self.assertEqual(len(engine.list_markers(p)), 2)
    def test_old_project_without_markers_loads(self):
        p = engine.new_project("t", 640, 360, 30)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.json")
            engine.save_project(p, f)
            disk = json.load(open(f, encoding="utf-8"))
            disk.pop("markers", None)  # 模拟 v0.4.1 及更早工程
            json.dump(disk, open(f, "w", encoding="utf-8"))
            q = engine.load_project(f)
            self.assertEqual(q["markers"], [])
            disk["markers"] = [{"f": 30, "label": "a"}, {"f": 30, "label": "dup"},
                               {"f": -5, "label": "bad"}, "junk", {"f": 10}]
            json.dump(disk, open(f, "w", encoding="utf-8"))
            q = engine.load_project(f)
            self.assertEqual([(m["f"], m["label"]) for m in q["markers"]],
                             [(10, ""), (30, "a")])


class V042ExportTargetTest(unittest.TestCase):
    """v0.4.2 ⑤ export 目标解析/校验（真渲染见像素类）。"""
    def setUp(self):
        self.p = engine.new_project("t", 1280, 720, 30)
    def test_target_derive_and_even(self):
        self.assertEqual(engine._export_target(self.p, None, None, None, "h264")[:4],
                         (1280, 720, 30.0, "libx264"))
        tw, th, tfps, enc, name = engine._export_target(self.p, 1080, 1920, 60, "h265")
        self.assertEqual((tw, th, tfps, enc, name), (1080, 1920, 60.0, "libx265", "h265"))
        tw, th, *_ = engine._export_target(self.p, 641, None, None, "h264")
        self.assertEqual((tw, th), (640, 360))  # 奇数取偶 + 按比例补高
        tw, th, *_ = engine._export_target(self.p, None, 360, None, "hevc")
        self.assertEqual((tw, th), (640, 360))
    def test_target_rejects(self):
        for kw in ({"width": 8}, {"height": 99999}, {"fps": 0}, {"fps": 999},
                   {"codec": "vp9"}):
            with self.assertRaises(ValueError, msg=str(kw)):
                engine._export_target(self.p, kw.get("width"), kw.get("height"),
                                      kw.get("fps"), kw.get("codec", "h264"))
    def test_h265_missing_encoder_chinese(self):
        orig = engine._encoder_available
        engine._encoder_available = lambda n: n != "libx265"
        try:
            with self.assertRaises(ValueError) as cm:
                engine._export_target(self.p, None, None, None, "h265")
            self.assertIn("libx265", str(cm.exception))
        finally:
            engine._encoder_available = orig


@unittest.skipUnless(engine.ffmpeg_path(), "需要 ffmpeg")
class V042PixelTest(unittest.TestCase):
    """v0.4.2 ③⑤⑥ 像素冒烟：不对称四象限素材核翻转/旋转方向、
    红绿蓝三段核倒放帧序与音频倒放、竖屏/h265/60fps、定格上轨。"""
    @classmethod
    def setUpClass(cls):
        import subprocess
        cls._tmp = tempfile.TemporaryDirectory()
        d = cls._tmp.name
        cls.quad = os.path.join(d, "quad.png")  # TL红 TR绿 BL蓝 BR白
        subprocess.run([engine.ffmpeg_path(), "-y", "-v", "error",
                        "-f", "lavfi", "-i", "color=c=black:s=64x64",
                        "-vf", ("drawbox=x=0:y=0:w=32:h=32:color=0xFF0000:t=fill,"
                                "drawbox=x=32:y=0:w=32:h=32:color=0x00FF00:t=fill,"
                                "drawbox=x=0:y=32:w=32:h=32:color=0x0000FF:t=fill,"
                                "drawbox=x=32:y=32:w=32:h=32:color=0xFFFFFF:t=fill"),
                        "-frames:v", "1", cls.quad], check=True)
        cls.rgb = os.path.join(d, "rgb.mp4")  # 0-.34红 .34-.67绿 .67-1蓝；音频仅前0.3s有声
        subprocess.run([engine.ffmpeg_path(), "-y", "-v", "error",
                        "-f", "lavfi", "-i", "color=c=0xFF0000:s=64x64:r=10:d=1",
                        "-f", "lavfi", "-i", "sine=frequency=880:d=1",
                        "-vf", ("drawbox=x=0:y=0:w=64:h=64:color=0x00FF00:t=fill:enable='between(t,0.34,0.67)',"
                                "drawbox=x=0:y=0:w=64:h=64:color=0x0000FF:t=fill:enable='between(t,0.67,1)'"),
                        "-af", "volume='if(lt(t,0.3),1,0)':eval=frame",
                        "-c:v", "libx264", "-crf", "10", "-c:a", "aac", "-shortest", cls.rgb],
                       check=True)
    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
    def _pixel(self, path, at, w, h, x, y):
        import subprocess
        r = subprocess.run([engine.ffmpeg_path(), "-v", "error", "-ss", f"{at:.3f}",
                            "-i", path, "-frames:v", "1", "-f", "rawvideo",
                            "-pix_fmt", "rgb24", "-"], capture_output=True)
        buf = r.stdout
        self.assertGreaterEqual(len(buf), w * h * 3, f"抽帧失败 {path}@{at}")
        i = (y * w + x) * 3
        return tuple(buf[i:i + 3])
    def _quad_project(self, **fx):
        p = engine.new_project("px", 64, 64, 10)
        m = engine.add_media(p, self.quad)
        c = engine.add_clip(p, m["id"], "V1", 0, 0, 1)
        if fx:
            engine.set_clip(p, c["id"], **fx)
        out = os.path.join(self._tmp.name, f"out_{abs(hash(tuple(sorted(fx.items()))))}.mp4")
        engine.export_mp4(p, out, crf=10, preset="ultrafast")
        return out
    def test_flip_h_direction(self):
        out = self._quad_project(flip_h=True)
        tl = self._pixel(out, 0.5, 64, 64, 16, 16)   # 原 TR 绿 -> TL
        tr = self._pixel(out, 0.5, 64, 64, 48, 16)   # 原 TL 红 -> TR
        self.assertGreater(tl[1], 180); self.assertLess(tl[0], 80)
        self.assertGreater(tr[0], 180); self.assertLess(tr[1], 80)
    def test_flip_v_direction(self):
        out = self._quad_project(flip_v=True)
        tl = self._pixel(out, 0.5, 64, 64, 16, 16)   # 原 BL 蓝 -> TL
        self.assertGreater(tl[2], 180); self.assertLess(tl[0], 80)
    def test_rotate90_clockwise(self):
        out = self._quad_project(rotate=90)
        tl = self._pixel(out, 0.5, 64, 64, 16, 16)   # CW: 原 BL 蓝 -> TL
        tr = self._pixel(out, 0.5, 64, 64, 48, 16)   # CW: 原 TL 红 -> TR
        self.assertGreater(tl[2], 180); self.assertLess(tl[0], 80)
        self.assertGreater(tr[0], 180); self.assertLess(tr[2], 80)
    def test_reverse_frame_and_audio_order(self):
        p = engine.new_project("rev", 64, 64, 10)
        m = engine.add_media(p, self.rgb)
        c = engine.add_clip(p, m["id"], "V1", 0, 0, 1)
        engine.set_clip(p, c["id"], reverse=True)
        out = os.path.join(self._tmp.name, "rev.mp4")
        engine.export_mp4(p, out, crf=10, preset="ultrafast")
        head = self._pixel(out, 0.1, 64, 64, 32, 32)  # 倒放头 = 源尾蓝
        tail = self._pixel(out, 0.9, 64, 64, 32, 32)  # 倒放尾 = 源头红
        self.assertGreater(head[2], 180); self.assertLess(head[0], 80)
        self.assertGreater(tail[0], 180); self.assertLess(tail[2], 80)
        samples, rate = engine._decode_pcm(out)
        def rms(seg):
            return (sum(x * x for x in seg) / max(1, len(seg))) ** 0.5
        head_rms = rms(samples[:int(rate * 0.25)])
        tail_rms = rms(samples[-int(rate * 0.25):])
        self.assertGreater(tail_rms, head_rms * 3)  # 有声段被倒到尾部
    def test_export_vertical_h265_60fps_and_chunked(self):
        p = engine.new_project("tgt", 128, 72, 30)
        m = engine.add_media(p, self.quad)
        engine.add_clip(p, m["id"], "V1", 0, 0, 1)
        out = os.path.join(self._tmp.name, "vert.mp4")
        r = engine.export_mp4(p, out, crf=28, preset="ultrafast",
                              width=72, height=128, fps=60, codec="h265")
        self.assertTrue(r["verify"]["ok"], r["verify"])
        self.assertEqual((r["width"], r["height"], r["codec"]), (72, 128, "h265"))
        self.assertEqual(r["video_codec"], "hevc")
        self.assertAlmostEqual(r["fps"], 60, delta=1)
        # 等比 pad 不拉伸：72x128 竖屏中 128x72 画面居中，顶部应为黑边
        top = self._pixel(out, 0.5, 72, 128, 36, 4)
        self.assertLess(max(top), 40)
        out2 = os.path.join(self._tmp.name, "vert_chunk.mp4")
        r2 = engine._export_chunked(p, out2, 28, "ultrafast", None, [0, 15, 30],
                                    width=72, height=128, fps=60, codec="h265")
        self.assertTrue(r2["verify"]["ok"], r2["verify"])
        self.assertEqual((r2["width"], r2["height"], r2["chunks"]), (72, 128, 2))
    def test_freeze_frame_to_track_one_undo(self):
        p = engine.new_project("fz", 64, 64, 30)
        m = engine.add_media(p, self.rgb)
        c = engine.add_clip(p, m["id"], "V1", 0, 0, 1)
        depth = len(p["_undo"])
        r = engine.freeze_frame(p, c["id"], at=0.5, duration=3.0)
        self.assertEqual(len(p["_undo"]), depth + 1)
        self.assertEqual(r["track_id"], "V2")  # 空闲视频轨
        self.assertEqual((r["clip"]["start_f"], engine.clip_dur_f(r["clip"])), (15, 90))
        self.assertEqual(r["media"]["kind"], "image")
        self.assertTrue(os.path.getsize(r["image"]) > 0)
        px = self._pixel(r["image"], 0, 64, 64, 32, 32)  # 0.5s 源帧为绿
        self.assertGreater(px[1], 150); self.assertLess(px[0], 100)
        engine.validate_project(p)
        engine.undo(p)
        self.assertEqual(engine.project_info(p)["clip_count"], 1)
        self.assertEqual(len(p["media"]), 1)
        with self.assertRaises(ValueError):
            engine.freeze_frame(p, c["id"], at=9.0)


class V05MagneticTest(unittest.TestCase):
    """v0.5 ① 主轨磁吸：默认开只影响新操作；移动重排/删除闭合/裁切波纹；
    关时与 v0.4 一致；转场重叠几何保持。"""
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"].append(video_media(dur=30.0))
    def _abc(self):
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        b = engine.add_clip(self.p, "m1", "V1", 2, 2, 4)
        c = engine.add_clip(self.p, "m1", "V1", 4, 4, 6)
        return a, b, c
    def test_default_on_and_delete_closes_gap(self):
        self.assertTrue(self.p["magnetic"])
        a, b, c = self._abc()
        r = engine.remove_clip(self.p, b["id"])  # 不给 ripple 也闭合
        self.assertTrue(r["magnetic"])
        self.assertEqual(c["start_f"], 60)
        engine.validate_project(self.p)
    def test_move_reorders_and_packs(self):
        a, b, c = self._abc()
        engine.move_clip(self.p, a["id"], 5.0)  # 拖到尾部 -> b,c,a 贴紧
        starts = {x["id"]: x["start_f"] for t in self.p["tracks"]
                  for x in t["clips"]}
        self.assertEqual((starts[b["id"]], starts[c["id"]], starts[a["id"]]),
                         (0, 60, 120))
        engine.validate_project(self.p)
    def test_trim_ripples_followers(self):
        a, b, c = self._abc()
        engine.trim_clip(self.p, a["id"], out_point=1.0)  # a 缩短 1s
        self.assertEqual((b["start_f"], c["start_f"]), (30, 90))
        engine.trim_clip(self.p, a["id"], out_point=3.0)  # a 拉长，后续右移
        self.assertEqual((b["start_f"], c["start_f"]), (90, 150))
        engine.validate_project(self.p)
    def test_magnetic_keeps_transition_overlap(self):
        a, b, c = self._abc()
        engine.add_transition(self.p, a["id"], b["id"], 0.5)
        engine.trim_clip(self.p, a["id"], out_point=1.5)
        # b 仍与 a 尾重叠 15f，c 贴 b 尾
        self.assertEqual(b["start_f"], engine.clip_end_f(a) - 15)
        self.assertEqual(c["start_f"], engine.clip_end_f(b))
        engine.validate_project(self.p)
    def test_off_restores_free_placement(self):
        a, b, c = self._abc()
        engine.set_magnetic(self.p, False)
        engine.remove_clip(self.p, b["id"])
        self.assertEqual(c["start_f"], 120)  # 空隙保留（v0.4 行为）
        engine.move_clip(self.p, c["id"], 10.0)
        self.assertEqual(c["start_f"], 300)
    def test_enabling_does_not_repack_existing(self):
        engine.set_magnetic(self.p, False)
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        b = engine.add_clip(self.p, "m1", "V1", 5, 2, 4)  # 存量空隙
        engine.set_magnetic(self.p, True)
        self.assertEqual(b["start_f"], 150)  # 开开关不改存量几何
    def test_non_main_track_unaffected(self):
        a = engine.add_clip(self.p, "m1", "V2", 0, 0, 2)
        b = engine.add_clip(self.p, "m1", "V2", 2, 2, 4)
        engine.remove_clip(self.p, a["id"])
        self.assertEqual(b["start_f"], 60)  # V2 非主轨，空隙保留


class V05CanvasTest(unittest.TestCase):
    """v0.5 ② 画布比例：预设保长边、transform 相对占比、字号面积比。"""
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"].append(video_media())
    def test_presets_keep_long_edge(self):
        for ratio, wh in (("9:16", (360, 640)), ("1:1", (640, 640)),
                          ("4:3", (640, 480)), ("3:4", (480, 640)),
                          ("21:9", (640, 274)), ("16:9", (640, 360))):
            p = engine.new_project("t", 640, 360, 30)
            r = engine.set_canvas(p, ratio=ratio)
            self.assertEqual((r["width"], r["height"]), wh, ratio)
    def test_transform_relative_and_clamped(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        engine.set_transform(self.p, c["id"], x=0.25, y=0.5, scale=0.5)
        engine.set_canvas(self.p, ratio="9:16")
        tr = c["transform"]
        self.assertEqual((tr["x"], tr["y"], tr["scale"]), (0.25, 0.5, 0.5))
        engine.set_transform(self.p, c["id"], x=1.9, y=-1.9, scale=0.5)
        engine.set_canvas(self.p, ratio="16:9")
        self.assertLessEqual(c["transform"]["x"], 0.95)   # 钳回可见
        self.assertGreaterEqual(c["transform"]["y"], -0.45)
    def test_title_fontsize_scales_with_area(self):
        t = engine.add_title(self.p, "标题", 0, 2, fontsize=48)
        engine.set_canvas(self.p, width=1280, height=720)  # 面积 x4 -> 字号 x2
        self.assertEqual(t["fontsize"], 96)
        engine.set_canvas(self.p, ratio="9:16")  # 720x1280 面积不变
        self.assertEqual((self.p["width"], self.p["height"]), (720, 1280))
        self.assertEqual(t["fontsize"], 96)
    def test_canvas_rejects_and_undo(self):
        with self.assertRaises(ValueError):
            engine.set_canvas(self.p, ratio="2:1")
        with self.assertRaises(ValueError):
            engine.set_canvas(self.p, width=8, height=8)
        engine.set_canvas(self.p, ratio="9:16")
        engine.undo(self.p)
        self.assertEqual((self.p["width"], self.p["height"]), (640, 360))


class V05SpeedCurveTest(unittest.TestCase):
    """v0.5 ③ 曲线变速：积分时长、分割重归一、与倒放互斥、钳制拒绝。"""
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"].append(video_media(dur=30.0))
        engine.set_magnetic(self.p, False)
    def test_duration_integral(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 10)  # 300f 源
        engine.set_clip(self.p, c["id"], speed_curve=[
            {"t": 0, "speed": 1}, {"t": 0.5, "speed": 2}, {"t": 1, "speed": 0.5}])
        # ∫=0.5*ln2/1 + 0.5*ln(0.25)/(-1.5)=0.8087 -> 243f
        self.assertEqual(engine.clip_dur_f(c), 243)
        self.assertAlmostEqual(c["speed"], 300 / 243, places=5)
    def test_constant_curve_equals_speed(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 10)
        engine.set_clip(self.p, c["id"], speed_curve=[
            {"t": 0, "speed": 2}, {"t": 1, "speed": 2}])
        self.assertEqual(engine.clip_dur_f(c), 150)
    def test_reverse_mutual_exclusion(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 4)
        engine.set_clip(self.p, c["id"], speed_curve=[
            {"t": 0, "speed": 1}, {"t": 1, "speed": 2}])
        with self.assertRaises(ValueError):
            engine.set_clip(self.p, c["id"], reverse=True)
        engine.set_clip(self.p, c["id"], speed_curve=False)
        engine.set_clip(self.p, c["id"], reverse=True)
        with self.assertRaises(ValueError):
            engine.set_clip(self.p, c["id"], speed_curve=[
                {"t": 0, "speed": 1}, {"t": 1, "speed": 2}])
    def test_curve_validation(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 4)
        for bad in ([{"t": 0, "speed": 0}], [{"t": 2, "speed": 1}],
                    [{"t": 0.5, "speed": 1}, {"t": 0.5, "speed": 2}],
                    [{"t": i / 20, "speed": 1} for i in range(17)],
                    [{"t": 0, "speed": float("nan")} ], "nope"):
            with self.assertRaises(ValueError, msg=str(bad)):
                engine.set_clip(self.p, c["id"], speed_curve=bad)
    def test_split_renormalizes_curve(self):
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 10)
        engine.set_clip(self.p, c["id"], speed_curve=[
            {"t": 0, "speed": 1}, {"t": 1, "speed": 1}])
        total = engine.clip_dur_f(c)
        r = engine.split_clip(self.p, c["id"], 5.0)
        self.assertEqual(engine.clip_dur_f(r["left"]) +
                         engine.clip_dur_f(r["right"]), total)
        self.assertEqual(r["right"]["in_f"], 150)
        # 非恒定曲线分割：两段时长和约等于整段（帧取整误差 ≤2）
        c2 = engine.add_clip(self.p, "m1", "V1", 20, 0, 10)
        engine.set_clip(self.p, c2["id"], speed_curve=[
            {"t": 0, "speed": 0.5}, {"t": 1, "speed": 2}])
        total2 = engine.clip_dur_f(c2)
        r2 = engine.split_clip(self.p, c2["id"], 20 + total2 / 60.0)
        self.assertAlmostEqual(engine.clip_dur_f(r2["left"]) +
                               engine.clip_dur_f(r2["right"]), total2, delta=2)
        engine.validate_project(self.p)
    def test_plain_speed_clears_curve_and_magnetic_repack(self):
        engine.set_magnetic(self.p, True)
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 4)
        b = engine.add_clip(self.p, "m1", "V1", 4, 4, 8)
        engine.set_clip(self.p, a["id"], speed_curve=[
            {"t": 0, "speed": 2}, {"t": 1, "speed": 2}])  # a 变 2s
        self.assertEqual(b["start_f"], 60)  # 磁吸贴紧
        engine.set_clip(self.p, a["id"], speed=1.0)
        self.assertNotIn("speed_curve", a)
        self.assertEqual(b["start_f"], 120)


class V05MaskChromaTest(unittest.TestCase):
    """v0.5 ④⑧ 蒙版/色键：set/sanitize/validate/轨道限制。"""
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"].append(video_media())
        self.c = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
    def test_mask_set_clear(self):
        engine.set_clip(self.p, self.c["id"], mask={
            "shape": "circle", "x": 0.1, "y": 0.1, "w": 0.8, "h": 0.8,
            "feather": 0.05, "invert": True})
        self.assertEqual(self.c["mask"]["shape"], "circle")
        self.assertTrue(self.c["mask"]["invert"])
        engine.set_clip(self.p, self.c["id"], mask=False)
        self.assertNotIn("mask", self.c)
    def test_mask_chroma_reject_bad(self):
        for kw in ({"mask": {"shape": "star", "x": 0, "y": 0, "w": 1, "h": 1}},
                   {"mask": {"shape": "rect", "x": float("nan"), "y": 0, "w": 1, "h": 1}},
                   {"chroma": {"color": "green", "similarity": 0.3, "blend": 0.1}},
                   {"chroma": {"color": "#00ff00", "similarity": float("inf"), "blend": 0}}):
            with self.assertRaises(ValueError, msg=str(kw)):
                engine.set_clip(self.p, self.c["id"], **kw)
    def test_chroma_set_normalizes(self):
        engine.set_clip(self.p, self.c["id"], chroma={
            "color": "00FF00", "similarity": 0.3, "blend": 0.1})
        self.assertEqual(self.c["chroma"]["color"], "#00ff00")
    def test_audio_track_rejects(self):
        self.p["media"].append(audio_media())
        a = engine.add_clip(self.p, "ma1", "A1", 0, 0, 2)
        with self.assertRaises(ValueError):
            engine.set_clip(self.p, a["id"], mask={
                "shape": "rect", "x": 0, "y": 0, "w": 1, "h": 1})
        with self.assertRaises(ValueError):
            engine.set_clip(self.p, a["id"], chroma={"color": "#00ff00"})


class V05BatchTest(unittest.TestCase):
    """v0.5 ⑥ 多选批量：一个撤销步、失败整体回滚、各 op 语义。"""
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"].append(video_media(dur=30.0))
        engine.set_magnetic(self.p, False)
        self.a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        self.b = engine.add_clip(self.p, "m1", "V1", 2, 2, 4)
        self.c = engine.add_clip(self.p, "m1", "V1", 4, 4, 6)
    def test_batch_mute_speed_one_undo(self):
        depth = len(self.p["_undo"])
        engine.batch_ops(self.p, [self.a["id"], self.c["id"]], "mute")
        self.assertEqual(len(self.p["_undo"]), depth + 1)
        self.assertEqual((self.a["volume"], self.b["volume"], self.c["volume"]),
                         (0.0, 1.0, 0.0))
        engine.undo(self.p)
        _, a2 = engine.find_clip(self.p, self.a["id"])
        self.assertEqual(a2["volume"], 1.0)
    def test_batch_move_keeps_relative(self):
        engine.batch_ops(self.p, [self.b["id"], self.c["id"]], "move",
                         {"delta_s": 3.0})
        self.assertEqual((self.b["start_f"], self.c["start_f"]), (150, 210))
        with self.assertRaises(ValueError):
            engine.batch_ops(self.p, [self.a["id"], self.b["id"]], "move",
                             {"delta_s": -1.0})
        self.assertEqual(self.b["start_f"], 150)  # 整体回滚
    def test_batch_duplicate_offset(self):
        r = engine.batch_ops(self.p, [self.a["id"], self.b["id"]], "duplicate",
                             {"offset_s": 6.0})
        self.assertEqual(len(r["new_ids"]), 2)
        starts = sorted(x["start_f"] for t in self.p["tracks"]
                        for x in t["clips"] if x["id"] in r["new_ids"])
        self.assertEqual(starts, [180, 240])  # 整体偏移 6s，相对位置不变
        engine.undo(self.p)  # 撤掉上面的复制，再验缺省偏移
        r2 = engine.batch_ops(self.p, [self.c["id"]], "duplicate")
        _, dup = engine.find_clip(self.p, r2["new_ids"][0])
        self.assertEqual(dup["start_f"], 180)  # 缺省偏移=选区跨度，排在选区后
    def test_batch_delete_and_rollback_on_bad_id(self):
        depth = len(self.p["_undo"])
        with self.assertRaises(ValueError):
            engine.batch_ops(self.p, [self.a["id"], "不存在"], "delete")
        self.assertEqual(len(self.p["_undo"]), depth)
        self.assertEqual(engine.project_info(self.p)["clip_count"], 3)
        engine.batch_ops(self.p, [self.a["id"], self.c["id"]], "delete")
        self.assertEqual(engine.project_info(self.p)["clip_count"], 1)
    def test_batch_speed_overlap_rolls_back(self):
        # 磁吸关：a 慢放变 4s 与 b 重叠，validate 拒绝且整体回滚
        with self.assertRaises(ValueError):
            engine.batch_ops(self.p, [self.a["id"]], "speed", {"speed": 0.5})
        _, a2 = engine.find_clip(self.p, self.a["id"])  # 回滚后重取引用
        self.assertEqual(a2["speed"], 1.0)
        self.assertEqual(engine.clip_dur_f(a2), 60)
    def test_batch_unknown_op(self):
        with self.assertRaises(ValueError):
            engine.batch_ops(self.p, [self.a["id"]], "explode")


class V05HistoryTest(unittest.TestCase):
    """v0.5 ⑦ Delta 历史：10000 片段深度 ≥50、唯一版本有界、
    落盘 delta 重开保深度、旧全量快照文件可开。"""
    def _big_project(self, n=10000):
        p = engine.new_project("big", 640, 360, 30)
        p["media"] = [video_media(dur=100000.0)]
        v1 = next(t for t in p["tracks"] if t["id"] == "V1")
        for i in range(n):
            v1["clips"].append({
                "id": f"c{i}", "media_id": "m1", "track_id": "V1",
                "start_f": i * 3, "in_f": 0, "out_f": 3, "speed": 1.0,
                "volume": 1.0, "opacity": 1.0,
                "color": {"brightness": 0, "contrast": 1, "saturation": 1, "hue": 0},
                "transform": {"x": 0, "y": 0, "scale": 1, "crop": 0},
                "keyframes": {}, "reverse": False, "flip_h": False,
                "flip_v": False, "rotate": 0})
        return p
    def test_depth_50_at_10000_clips(self):
        p = self._big_project()
        self.assertEqual(engine._history_cap(p), 50)
        for i in range(60):
            engine.set_track_volume(p, "V1", 0.5 + (i % 2) * 0.1)
        self.assertEqual(len(p["_undo"]), 50)
        unique = engine._history_unique_clips(p)
        self.assertLessEqual(unique, 10000 + 60)  # 去重：非 50x10000
        for _ in range(50):
            engine.undo(p)
        self.assertEqual(len(p["_undo"]), 0)
        engine.redo(p)
    def test_delta_disk_roundtrip_keeps_depth(self):
        p = self._big_project(2000)
        for i in range(55):
            engine.set_clip(p, "c0", volume=0.5 + (i % 2) * 0.1) \
                if False else engine.set_track_volume(p, "V1", 0.5 + (i % 2) * 0.1)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "big.json")
            engine.save_project(p, f)
            with open(f, encoding="utf-8") as fh:
                disk = json.load(fh)
            self.assertEqual(len(disk["_undo"]), 50)
            self.assertTrue(all(x.get("_delta") == 1 for x in disk["_undo"]))
            q = engine.load_project(f)
            self.assertEqual(len(q["_undo"]), 50)
            self.assertEqual(engine._total_clips(q), 2000)
            for _ in range(50):
                engine.undo(q)
            self.assertEqual(engine._total_clips(q), 2000)
    def test_old_full_snapshot_file_opens(self):
        p = engine.new_project("t", 640, 360, 30)
        p["media"].append(video_media())
        c = engine.add_clip(p, "m1", "V1", 0, 0, 2)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.json")
            engine.save_project(p, f)
            with open(f, encoding="utf-8") as fh:
                disk = json.load(fh)
            self.assertTrue(all("_delta" not in x for x in disk["_undo"]))
            disk.pop("magnetic", None)  # 模拟 v0.4 工程文件
            with open(f, "w", encoding="utf-8") as fh:
                json.dump(disk, fh)
            q = engine.load_project(f)
            self.assertTrue(q["magnetic"])  # 默认开，不改几何
            self.assertEqual(engine._total_clips(q), 1)
            engine.undo(q)
            self.assertEqual(engine._total_clips(q), 0)


class V05SanitizeTamperTest(unittest.TestCase):
    """v0.5 篡改清洗：曲线/蒙版/色键/magnetic/beats 非法值不毒化。"""
    def test_tampered_v05_fields(self):
        p = engine.new_project("t", 640, 360, 30)
        p["media"].append(video_media())
        c = engine.add_clip(p, "m1", "V1", 0, 0, 2)
        with tempfile.TemporaryDirectory() as d:
            f = os.path.join(d, "p.json")
            engine.save_project(p, f)
            with open(f, encoding="utf-8") as fh:
                disk = json.load(fh)
            disk["magnetic"] = "yes"
            disk["beats"] = {"media_id": 5, "bpm": "fast",
                             "beats_s": [1.0, float("nan") if False else "x", -3, 2.0]}
            clip = next(x for t in disk["tracks"] for x in t["clips"])
            clip["speed_curve"] = [{"t": 0, "speed": 999}, {"t": 1, "speed": 1}]
            clip["mask"] = {"shape": "rect", "x": "evil", "y": 0, "w": 1, "h": 1}
            clip["chroma"] = {"color": "red;drop", "similarity": 9, "blend": -1}
            clip["reverse"] = True  # 与曲线同存：保倒放丢曲线
            with open(f, "w", encoding="utf-8") as fh:
                json.dump(disk, fh)
            q = engine.load_project(f)
            self.assertTrue(q["magnetic"])
            self.assertEqual(q["beats"]["beats_s"], [1.0, 2.0])
            self.assertIsNone(q["beats"]["bpm"])
            _, qc = engine.find_clip(q, c["id"])
            self.assertNotIn("speed_curve", qc)
            self.assertNotIn("mask", qc)
            # chroma 颜色非法整条丢弃
            self.assertNotIn("chroma", qc)
            engine.validate_project(q)


@unittest.skipUnless(engine.ffmpeg_path(), "需要 ffmpeg")
class V05PixelTest(unittest.TestCase):
    """v0.5 像素级：曲线变速时长/帧序、蒙版 alpha、色键透明、
    比例切换不跑偏、区域导出时长、节拍检测。"""
    @classmethod
    def setUpClass(cls):
        import subprocess
        cls._tmp = tempfile.TemporaryDirectory()
        d = cls._tmp.name
        ff = engine.ffmpeg_path()
        cls.rgb = os.path.join(d, "rgb.mp4")  # 0-2红 2-3蓝 + sine
        subprocess.run([ff, "-y", "-v", "error",
                        "-f", "lavfi", "-i", "color=c=0xFF0000:s=64x64:r=10:d=3",
                        "-f", "lavfi", "-i", "sine=frequency=440:d=3",
                        "-vf", "drawbox=x=0:y=0:w=64:h=64:color=0x0000FF:t=fill:enable='between(t,2,3)'",
                        "-c:v", "libx264", "-crf", "10", "-c:a", "aac",
                        "-shortest", cls.rgb], check=True)
        cls.green = os.path.join(d, "green.png")
        cls.blue = os.path.join(d, "blue.png")
        cls.chroma_png = os.path.join(d, "chroma.png")
        subprocess.run([ff, "-y", "-v", "error", "-f", "lavfi",
                        "-i", "color=c=0x00FF00:s=64x64", "-frames:v", "1",
                        cls.green], check=True)
        subprocess.run([ff, "-y", "-v", "error", "-f", "lavfi",
                        "-i", "color=c=0x0000FF:s=64x64", "-frames:v", "1",
                        cls.blue], check=True)
        subprocess.run([ff, "-y", "-v", "error", "-f", "lavfi",
                        "-i", "color=c=0x00FF00:s=64x64",
                        "-vf", "drawbox=x=16:y=16:w=32:h=32:color=0xFF0000:t=fill",
                        "-frames:v", "1", cls.chroma_png], check=True)
        # 节拍素材：每 0.5s 一个短促正弦脉冲，共 4s（120 BPM）
        cls.clicks = os.path.join(d, "clicks.wav")
        subprocess.run([ff, "-y", "-v", "error", "-f", "lavfi",
                        "-i", "sine=frequency=1000:d=4",
                        "-af", "volume='if(lt(mod(t,0.5),0.05),1,0)':eval=frame",
                        cls.clicks], check=True)
    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
    def _pixel(self, path, at, w=64, h=64, x=32, y=32):
        import subprocess
        r = subprocess.run([engine.ffmpeg_path(), "-v", "error", "-ss", f"{at:.3f}",
                            "-i", path, "-frames:v", "1", "-f", "rawvideo",
                            "-pix_fmt", "rgb24", "-"], capture_output=True)
        i = (y * w + x) * 3
        self.assertGreaterEqual(len(r.stdout), w * h * 3)
        return tuple(r.stdout[i:i + 3])
    def test_curve_export_duration_and_order(self):
        p = engine.new_project("curve", 64, 64, 10)
        m = engine.add_media(p, self.rgb)
        c = engine.add_clip(p, m["id"], "V1", 0, 0, 3)
        engine.set_clip(p, c["id"], speed_curve=[
            {"t": 0, "speed": 1}, {"t": 0.5, "speed": 2}, {"t": 1, "speed": 0.5}])
        out = os.path.join(self._tmp.name, "curve.mp4")
        r = engine.export_mp4(p, out, crf=10, preset="ultrafast")
        self.assertAlmostEqual(r["duration"], 2.4, delta=0.15)  # 3*0.8087
        self.assertGreater(self._pixel(out, 0.2)[0], 180)   # 头红
        self.assertGreater(self._pixel(out, 2.2)[2], 180)   # 尾蓝
        self.assertTrue(r["has_audio"])
    def test_mask_alpha_pixel(self):
        p = engine.new_project("mask", 64, 64, 10)
        mb = engine.add_media(p, self.blue)
        mg = engine.add_media(p, self.green)
        engine.add_clip(p, mb["id"], "V1", 0, 0, 1)
        c = engine.add_clip(p, mg["id"], "V2", 0, 0, 1)
        engine.set_clip(p, c["id"], mask={"shape": "rect", "x": 0.25, "y": 0.25,
                                          "w": 0.5, "h": 0.5, "feather": 0.05})
        out = os.path.join(self._tmp.name, "mask.mp4")
        engine.export_mp4(p, out, crf=10, preset="ultrafast")
        self.assertGreater(self._pixel(out, 0.5)[1], 180)        # 中心绿
        corner = self._pixel(out, 0.5, x=4, y=4)
        self.assertGreater(corner[2], 180)                        # 角落透蓝
        self.assertLess(corner[1], 80)
    def test_chroma_transparent_pixel(self):
        p = engine.new_project("chroma", 64, 64, 10)
        mb = engine.add_media(p, self.blue)
        mc = engine.add_media(p, self.chroma_png)
        engine.add_clip(p, mb["id"], "V1", 0, 0, 1)
        c = engine.add_clip(p, mc["id"], "V2", 0, 0, 1)
        engine.set_clip(p, c["id"], chroma={"color": "#00ff00",
                                            "similarity": 0.3, "blend": 0.1})
        out = os.path.join(self._tmp.name, "chroma.mp4")
        engine.export_mp4(p, out, crf=10, preset="ultrafast")
        self.assertGreater(self._pixel(out, 0.5)[0], 180)        # 中心红保留
        corner = self._pixel(out, 0.5, x=4, y=4)
        self.assertGreater(corner[2], 180)                        # 绿幕透蓝
        self.assertLess(corner[1], 80)
    def test_canvas_switch_keeps_center(self):
        p = engine.new_project("cv", 128, 72, 10)
        m = engine.add_media(p, self.green)
        engine.add_clip(p, m["id"], "V1", 0, 0, 1)
        engine.set_canvas(p, ratio="9:16")
        self.assertEqual((p["width"], p["height"]), (72, 128))
        out = os.path.join(self._tmp.name, "cv.mp4")
        r = engine.export_mp4(p, out, crf=10, preset="ultrafast")
        self.assertEqual((r["width"], r["height"]), (72, 128))
        # 128x72 绿画面等比放入 72x128：中心绿、上下黑边不跑偏
        self.assertGreater(self._pixel(out, 0.5, w=72, h=128, x=36, y=64)[1], 150)
        self.assertLess(max(self._pixel(out, 0.5, w=72, h=128, x=36, y=4)), 40)
    def test_range_export_duration_and_content(self):
        p = engine.new_project("range", 64, 64, 10)
        m = engine.add_media(p, self.rgb)
        engine.add_clip(p, m["id"], "V1", 0, 0, 3)
        engine.add_subtitle(p, "区间字幕", 1.6, 0.8)
        out = os.path.join(self._tmp.name, "range.mp4")
        r = engine.export_mp4(p, out, crf=10, preset="ultrafast",
                              range_start=1.5, range_end=2.5)
        self.assertAlmostEqual(r["duration"], 1.0, delta=0.12)
        # 64px 小画布字幕盒盖住中心，取顶部像素核画面；中心暗=字幕已裁入
        self.assertGreater(self._pixel(out, 0.2, y=8)[0], 180)   # 1.7s 红
        self.assertGreater(self._pixel(out, 0.8, y=8)[2], 180)   # 2.3s 蓝
        self.assertLess(max(self._pixel(out, 0.2)), 60)          # 字幕盒在
        with self.assertRaises(ValueError):
            engine.export_mp4(p, out, range_start=2.5, range_end=1.5)
        with self.assertRaises(ValueError):
            engine.export_mp4(p, out, range_start=99)
    def test_beats_detection_and_markers(self):
        r = engine.detect_beats(self.clicks)
        self.assertGreaterEqual(len(r["beats_s"]), 6)
        self.assertAlmostEqual(r["bpm"], 120, delta=12)
        p = engine.new_project("beats", 64, 64, 30)
        m = engine.add_media(p, self.clicks)
        r2 = engine.apply_beats(p, m["id"], apply_markers=True)
        self.assertGreater(r2["markers_added"], 0)
        self.assertTrue(all(mk["label"] == "节拍" for mk in p["markers"]))
        self.assertEqual(p["beats"]["bpm"], r2["bpm"])
        engine.undo(p)
        self.assertEqual(p["markers"], [])



class V06LogicTest(unittest.TestCase):
    """v0.6 逻辑层：复合打包/解组/深度上限、多机位手动偏移切点、
    模板存取结构、贴纸/特效/花字预设表、说话人着色、sanitize 篡改。"""

    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"].append(video_media("m1", 20.0))
        self.p["media"].append(video_media("m2", 20.0))
        engine.set_magnetic(self.p, False)

    def test_compound_pack_uncompound_roundtrip(self):
        a = engine.add_clip(self.p, "m1", "V1", 1, 0, 3)
        b = engine.add_clip(self.p, "m2", "V2", 2, 0, 2)
        title = engine.add_title(self.p, "内标题", 1.5, 1)
        r = engine.compound_clips(self.p, [a["id"], b["id"], title["id"]],
                                  name="组1")
        comp = r["clip"]
        self.assertEqual(r["track_id"], "V1")
        self.assertEqual((comp["start_f"], comp["in_f"], comp["out_f"]),
                         (30, 0, 90))  # span 1s..4s
        self.assertEqual(engine.project_info(self.p)["compound_count"], 1)
        # 移动+变速后解组：内部片段仿射映射（起点 2s、速度 x2）
        engine.move_clip(self.p, comp["id"], 2.0)
        engine.set_clip(self.p, comp["id"], speed=2.0)
        out = engine.uncompound_clip(self.p, comp["id"])
        self.assertEqual(len(out["restored"]), 3)
        self.assertEqual(out["dropped"], [])
        _t, ra = engine.find_clip(self.p, a["id"])
        self.assertEqual(ra["start_f"], 60)          # 2s
        self.assertAlmostEqual(ra["speed"], 2.0)
        self.assertEqual(engine.clip_dur_f(ra), 45)  # 3s 源 /2 倍 = 1.5s
        _t, rb = engine.find_clip(self.p, b["id"])
        self.assertEqual(rb["start_f"], 75)          # 2 + (2-1)/2 = 2.5s
        engine.validate_project(self.p)

    def test_compound_refusals(self):
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        b = engine.add_clip(self.p, "m1", "V1", 3, 3, 6)
        c = engine.add_clip(self.p, "m1", "V1", 6, 6, 9)
        with self.assertRaises(ValueError):  # 只选 1 个
            engine.compound_clips(self.p, [a["id"]])
        engine.add_transition(self.p, b["id"], c["id"], 0.5)
        with self.assertRaises(ValueError) as cm:  # 跨界转场
            engine.compound_clips(self.p, [a["id"], b["id"]])
        self.assertIn("转场", str(cm.exception))
        # 落轨被未选片段占用
        p2 = engine.new_project("t2", 640, 360, 30)
        p2["media"].append(video_media("m1", 20.0))
        engine.set_magnetic(p2, False)
        x = engine.add_clip(p2, "m1", "V1", 0, 0, 2)
        engine.add_clip(p2, "m1", "V1", 2, 2, 4)
        y = engine.add_clip(p2, "m2" if False else "m1", "V2", 3, 0, 2)
        with self.assertRaises(ValueError) as cm:
            engine.compound_clips(p2, [x["id"], y["id"]])
        self.assertIn("占用", str(cm.exception))

    def test_compound_depth_cap_and_media_guard(self):
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        b = engine.add_clip(self.p, "m1", "V2", 0, 0, 2)
        cur = engine.compound_clips(self.p, [a["id"], b["id"]])["clip"]
        for level in (2, 3, 4):
            d = engine.add_clip(self.p, "m1", "V2", 0, 0, 2)
            cur = engine.compound_clips(self.p, [cur["id"], d["id"]])["clip"]
            self.assertEqual(engine._compound_depth(cur), level)
        d = engine.add_clip(self.p, "m1", "V2", 0, 0, 2)
        with self.assertRaises(ValueError) as cm:
            engine.compound_clips(self.p, [cur["id"], d["id"]])
        self.assertIn("上限", str(cm.exception))
        with self.assertRaises(ValueError) as cm:  # 媒体被复合内部引用
            engine.remove_media(self.p, "m1")
        self.assertIn("复合", str(cm.exception))
        with self.assertRaises(ValueError):  # 复合不能分离音频/定格/粗剪
            engine.split_audio(self.p, cur["id"])
        with self.assertRaises(ValueError):
            engine.freeze_frame(self.p, cur["id"])
        with self.assertRaises(ValueError):
            engine.autocut(self.p, cur["id"])

    def test_multicam_manual_cut_apply(self):
        r = engine.create_multicam(self.p, ["m1", "m2"], offsets_s=[0, 1.2])
        self.assertEqual(r["offsets_s"], [0.0, 1.2])
        self.assertAlmostEqual(r["duration_s"], 18.8, delta=0.01)
        engine.multicam_cut(self.p, 2.0, 2)
        engine.multicam_cut(self.p, 4.0, 1)
        with self.assertRaises(ValueError):
            engine.multicam_cut(self.p, 5.0, 3)      # 机位越界
        with self.assertRaises(ValueError):
            engine.multicam_cut(self.p, 99.0, 1)     # 切点超时长
        out = engine.apply_multicam(self.p)
        clips = out["clips"]
        self.assertEqual([c["angle"] for c in clips], [1, 2, 1])
        _t, seg2 = engine.find_clip(self.p, clips[1]["clip_id"])
        self.assertEqual((seg2["start_f"], seg2["in_f"], seg2["out_f"]),
                         (60, 96, 156))  # 2s 起，源 = 2+1.2=3.2s
        # replace 重铺不叠加
        engine.multicam_cut(self.p, 3.0, 2)
        out2 = engine.apply_multicam(self.p, replace=True, audio_angle=1)
        v1 = engine.get_track(self.p, "V1")["clips"]
        self.assertEqual(len(v1), len(out2["clips"]))
        vols = {c["angle"]: c["volume"] for c in v1}
        self.assertEqual(vols[1], 1.0)
        self.assertEqual(vols[2], 0.0)
        with self.assertRaises(ValueError):  # 目标轨被占用
            engine.apply_multicam(self.p)
        with self.assertRaises(ValueError):  # 机位数非法
            engine.create_multicam(self.p, ["m1"], offsets_s=[0])

    def test_template_list_and_save_structure(self):
        names = [t["name"] for t in engine.list_templates("/nonexistent_tpl_dir")]
        self.assertEqual(names, ["talking_vertical", "product_showcase",
                                 "travel_mix", "big_caption", "pip_explain",
                                 "intro_outro"])
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        engine.add_title(self.p, "我的标题", 0, 2)
        with tempfile.TemporaryDirectory() as d:
            r = engine.save_template(self.p, "我的模板", templates_dir=d)
            self.assertEqual(r["slots"], 1)
            with open(r["path"], encoding="utf-8") as f:
                raw = f.read()
            self.assertNotIn("/nonexistent", raw)  # 媒体路径已去除
            self.assertIn("我的标题", raw)
            listed = engine.list_templates(d)
            self.assertEqual(listed[-1]["name"], "我的模板")
            self.assertFalse(listed[-1]["builtin"])
            with self.assertRaises(ValueError):  # 同名拒绝覆盖
                engine.save_template(self.p, "我的模板", templates_dir=d)
            with self.assertRaises(ValueError):  # 路径穿越名拒绝
                engine.save_template(self.p, "../evil", templates_dir=d)

    def test_sticker_effect_title_preset_tables(self):
        stickers = engine.list_stickers()
        self.assertGreaterEqual(len(stickers), 12)
        self.assertEqual({s["name"] for s in stickers} >=
                         {"arrow", "circle", "star", "heart", "check",
                          "exclaim", "underline", "bubble"}, True)
        with tempfile.TemporaryDirectory() as d:
            for s in stickers:
                path = os.path.join(d, s["name"] + ".png")
                engine.render_sticker_png(s["name"], "#FF0000", path)
                with open(path, "rb") as f:
                    self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
        presets = engine.list_title_presets()
        self.assertGreaterEqual(len(presets), 8)
        title = engine.apply_title_preset(self.p, "poster", text="大字",
                                          start=0, duration=3)
        self.assertEqual(title["style"]["preset"], "poster")
        self.assertEqual(title["style"]["anim"], "zoom")
        title2 = engine.apply_title_preset(self.p, "typewriter", text="打字机效果",
                                           start=4, duration=3)
        self.assertEqual(title2["style"]["anim"], "typewriter")
        with self.assertRaises(ValueError):
            engine.apply_title_preset(self.p, "不存在的预设", text="x")
        c = engine.add_clip(self.p, "m1", "V1", 0, 0, 3)
        r = engine.apply_effect(self.p, c["id"], "shake", amount=0.8)
        self.assertGreater(len(c["keyframes"]["x"]), 4)
        r = engine.apply_effect(self.p, c["id"], "zoom_punch")
        self.assertGreater(c["keyframes"]["scale"][0]["v"], 1.0)
        engine.apply_effect(self.p, c["id"], "vignette", amount=0.9)
        self.assertIn("vignette", engine._effect_chain(c))
        engine.apply_effect(self.p, c["id"], "none")
        self.assertNotIn("effect", c)
        with self.assertRaises(ValueError):
            engine.apply_effect(self.p, c["id"], "不存在的特效")

    def test_speaker_colors_grouping(self):
        s1 = engine.add_subtitle(self.p, "甲说", 0, 1)
        s2 = engine.add_subtitle(self.p, "甲又说", 1, 1)
        s3 = engine.add_subtitle(self.p, "乙说", 2, 1)
        manual = engine.add_subtitle(self.p, "手写字幕", 3, 1)
        for c, src, seg in ((s1, "clipA", 0), (s2, "clipA", 1), (s3, "clipB", 0)):
            c["asr_model"] = "small"
            c["asr_src_clip"] = src
            c["asr_seg"] = seg
        r = engine.subtitle_speaker_colors(self.p)
        self.assertEqual(r["colored"], 3)
        self.assertEqual(s1["color"], s2["color"])
        self.assertNotEqual(s1["color"], s3["color"])
        self.assertNotIn("color", manual)
        self.assertEqual([s["speaker"] for s in r["speakers"]], [0, 1])

    def test_sanitize_v06_tamper(self):
        a = engine.add_clip(self.p, "m1", "V1", 0, 0, 2)
        b = engine.add_clip(self.p, "m1", "V2", 0, 0, 2)
        comp = engine.compound_clips(self.p, [a["id"], b["id"]])["clip"]
        engine.apply_effect(self.p, comp["id"], "flash")
        engine.create_multicam(self.p, ["m1", "m2"], offsets_s=[0, 0.5])
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "proj.json")
            engine.save_project(self.p, path)
            q = engine.load_project(path)
            qc = next(c for t in q["tracks"] for c in t["clips"]
                      if c.get("compound"))
            self.assertEqual(qc["effect"]["name"], "flash")
            self.assertEqual(len(q["multicam"]), 1)
            # 篡改：坏特效/坏多机位机位/坏花字样式 -> 清洗不毒化
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            for t in data["tracks"]:
                for c in t["clips"]:
                    if c.get("compound"):
                        c["effect"] = {"name": "evil", "params": {}}
            data["multicam"][0]["cuts"] = [{"at_f": 10, "angle": 99}]
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            q2 = engine.load_project(path)
            qc2 = next(c for t in q2["tracks"] for c in t["clips"]
                       if c.get("compound"))
            self.assertNotIn("effect", qc2)
            self.assertEqual(q2["multicam"][0]["cuts"], [])
            engine.validate_project(q2)


@unittest.skipUnless(engine.ffmpeg_path(), "需要 ffmpeg")
class V06PixelTest(unittest.TestCase):
    """v0.6 像素/时长级：复合导出内容对位+转场+变速、多机位波形对齐
    偏移读数、模板工程可导出、贴纸/花字/特效导出可见、说话人字幕色。"""
    @classmethod
    def setUpClass(cls):
        import subprocess
        cls._tmp = tempfile.TemporaryDirectory()
        d = cls._tmp.name
        ff = engine.ffmpeg_path()
        def color_video(name, color, dur=4, bursts=None):
            path = os.path.join(d, name)
            af = "volume=0.2"
            if bursts:
                cond = "+".join(f"between(t,{b},{b + 0.12})" for b in bursts)
                af = f"volume='if(gt({cond},0),1,0)':eval=frame"
            subprocess.run([ff, "-y", "-v", "error",
                            "-f", "lavfi", "-i",
                            f"color=c={color}:s=160x90:r=10:d={dur}",
                            "-f", "lavfi", "-i", f"sine=frequency=660:d={dur}",
                            "-af", af, "-c:v", "libx264", "-crf", "10",
                            "-c:a", "aac", "-shortest", path], check=True)
            return path
        cls.red = color_video("red.mp4", "0xFF0000")
        cls.blue = color_video("blue.mp4", "0x0000FF")
        cls.white = color_video("white.mp4", "0xFFFFFF", dur=2)
        cls.black = color_video("black.mp4", "0x000000", dur=3)
        # 多机位：同拍脉冲，机位2 晚 1.2s 出现（红/蓝区分画面）
        cls.cam1 = color_video("cam1.mp4", "0xFF0000", dur=5,
                               bursts=[1.0, 2.0, 3.0])
        cls.cam2 = color_video("cam2.mp4", "0x0000FF", dur=6.4,
                               bursts=[2.2, 3.2, 4.2])
    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
    def _frame(self, path, at, w=160, h=90):
        import subprocess
        r = subprocess.run([engine.ffmpeg_path(), "-v", "error",
                            "-ss", f"{at:.3f}", "-i", path, "-frames:v", "1",
                            "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                           capture_output=True)
        self.assertGreaterEqual(len(r.stdout), w * h * 3, f"抽帧失败 {path}@{at}")
        return r.stdout[:w * h * 3]
    def _pixel(self, path, at, w=160, h=90, x=80, y=45):
        buf = self._frame(path, at, w, h)
        i = (y * w + x) * 3
        return tuple(buf[i:i + 3])
    def _bright(self, path, at, w=160, h=90):
        buf = self._frame(path, at, w, h)
        return sum(1 for i in range(0, len(buf), 3) if buf[i] > 150)

    def test_compound_export_content_transition_speed(self):
        p = engine.new_project("cmp", 160, 90, 10)
        engine.set_magnetic(p, False)
        mr = engine.add_media(p, self.red)
        mb = engine.add_media(p, self.blue)
        a = engine.add_clip(p, mr["id"], "V1", 0, 0, 2)
        b = engine.add_clip(p, mb["id"], "V1", 2, 0, 2)
        comp = engine.compound_clips(p, [a["id"], b["id"]])["clip"]
        tail = engine.add_clip(p, mr["id"], "V1", 4, 0, 2)
        engine.add_transition(p, comp["id"], tail["id"], 1.0, "cross_dissolve")
        out = os.path.join(self._tmp.name, "cmp.mp4")
        r = engine.export_mp4(p, out, crf=12, preset="ultrafast")
        self.assertEqual(r["compounds_rendered"], 1)
        self.assertAlmostEqual(r["duration"], 5.0, delta=0.2)
        self.assertGreater(self._pixel(out, 0.5)[0], 170)   # 复合内红
        self.assertGreater(self._pixel(out, 2.5)[2], 170)   # 复合内蓝
        mid = self._pixel(out, 3.5)                          # 转场中点混合
        self.assertGreater(mid[0], 60)
        self.assertGreater(mid[2], 60)
        self.assertGreater(self._pixel(out, 4.7)[0], 170)   # 尾红
        # 变速：复合 2 倍速 -> 总时长缩短，内容顺序不变
        engine.remove_transition(p, comp["id"])
        engine.remove_clip(p, tail["id"])
        engine.set_clip(p, comp["id"], speed=2.0)
        out2 = os.path.join(self._tmp.name, "cmp2.mp4")
        r2 = engine.export_mp4(p, out2, crf=12, preset="ultrafast")
        self.assertAlmostEqual(r2["duration"], 2.0, delta=0.2)
        self.assertGreater(self._pixel(out2, 0.4)[0], 170)
        self.assertGreater(self._pixel(out2, 1.6)[2], 170)
        # 裁切窗：只取子时间线 1..3s（红尾+蓝头）
        engine.set_clip(p, comp["id"], speed=1.0)
        engine.trim_clip(p, comp["id"], in_point=1.0, out_point=3.0)
        out3 = os.path.join(self._tmp.name, "cmp3.mp4")
        r3 = engine.export_mp4(p, out3, crf=12, preset="ultrafast")
        self.assertAlmostEqual(r3["duration"], 2.0, delta=0.2)
        self.assertGreater(self._pixel(out3, 0.4)[0], 170)
        self.assertGreater(self._pixel(out3, 1.6)[2], 170)

    def test_nested_compound_export(self):
        p = engine.new_project("nest", 160, 90, 10)
        engine.set_magnetic(p, False)
        mr = engine.add_media(p, self.red)
        mb = engine.add_media(p, self.blue)
        a = engine.add_clip(p, mr["id"], "V1", 0, 0, 2)
        b = engine.add_clip(p, mb["id"], "V1", 2, 0, 2)
        inner = engine.compound_clips(p, [a["id"], b["id"]])["clip"]
        title = engine.add_title(p, "嵌套", 0.5, 2, fontsize=36)
        outer = engine.compound_clips(p, [inner["id"], title["id"]])["clip"]
        self.assertEqual(engine._compound_depth(outer), 2)
        out = os.path.join(self._tmp.name, "nest.mp4")
        r = engine.export_mp4(p, out, crf=12, preset="ultrafast")
        self.assertAlmostEqual(r["duration"], 4.0, delta=0.2)
        self.assertGreater(self._pixel(out, 3.5)[2], 170)
        self.assertGreater(self._bright(out, 1.2), 30)  # 内标题可见

    def test_multicam_waveform_align_and_cut_export(self):
        p = engine.new_project("mc", 160, 90, 10)
        m1 = engine.add_media(p, self.cam1)
        m2 = engine.add_media(p, self.cam2)
        r = engine.create_multicam(p, [m1["id"], m2["id"]])
        self.assertAlmostEqual(r["offsets_s"][1], 1.2, delta=0.06)
        self.assertGreater(r["align_scores"][1], 0.5)
        engine.multicam_cut(p, 2.0, 2)
        engine.apply_multicam(p)
        out = os.path.join(self._tmp.name, "mc.mp4")
        res = engine.export_mp4(p, out, crf=12, preset="ultrafast",
                                range_start=0, range_end=4)
        self.assertAlmostEqual(res["duration"], 4.0, delta=0.2)
        self.assertGreater(self._pixel(out, 1.0)[0], 170)  # 机位1 红
        self.assertGreater(self._pixel(out, 3.0)[2], 170)  # 机位2 蓝

    def test_templates_apply_and_export(self):
        with tempfile.TemporaryDirectory() as d:
            for name in ("talking_vertical", "product_showcase", "travel_mix",
                         "big_caption", "pip_explain", "intro_outro"):
                p = engine.apply_template(
                    name, templates_dir=d,
                    assets_dir=os.path.join(d, "assets"))
                engine.validate_project(p)
                self.assertGreater(engine.project_duration(p), 3)
                self.assertTrue(p["template"]["slots"])
            p = engine.apply_template("product_showcase", templates_dir=d,
                                      assets_dir=os.path.join(d, "assets"))
            out = os.path.join(d, "tpl.mp4")
            r = engine.export_mp4(p, out, crf=16, preset="ultrafast",
                                  width=320, height=180)
            self.assertTrue(r["verify"]["ok"])
            self.assertAlmostEqual(r["duration"], 8.0, delta=0.3)
            self.assertGreater(self._bright(out, 1.0, 320, 180), 500)
            # 用户模板往返：存 -> apply -> 可导出
            src = engine.new_project("src", 160, 90, 10)
            mr = engine.add_media(src, self.red)
            engine.add_clip(src, mr["id"], "V1", 0, 0, 2)
            engine.save_template(src, "往返模板", templates_dir=d)
            p2 = engine.apply_template("往返模板", templates_dir=d,
                                       assets_dir=os.path.join(d, "assets"))
            out2 = os.path.join(d, "tpl2.mp4")
            r2 = engine.export_mp4(p2, out2, crf=16, preset="ultrafast")
            self.assertAlmostEqual(r2["duration"], 2.0, delta=0.2)

    def test_sticker_and_effect_export_visible(self):
        with tempfile.TemporaryDirectory() as d:
            p = engine.new_project("stk", 160, 90, 10)
            mk = engine.add_media(p, self.black)
            engine.add_clip(p, mk["id"], "V1", 0, 0, 3)
            r = engine.add_sticker(p, "star", start=0, duration=3,
                                   color="#FFD600", scale=0.5, anim="pop",
                                   assets_dir=os.path.join(d, ".canvaspr_stickers"))
            self.assertTrue(os.path.exists(r["image"]))
            self.assertIn("scale", r["clip"]["keyframes"])
            out = os.path.join(d, "stk.mp4")
            engine.export_mp4(p, out, crf=12, preset="ultrafast")
            center = self._pixel(out, 1.5)
            self.assertGreater(center[0], 170)   # 黄星中心 R
            self.assertGreater(center[1], 140)   # 黄星中心 G
            self.assertLess(center[2], 90)
            # 闪白：入场帧明显亮于后段
            p2 = engine.new_project("fx", 160, 90, 10)
            mb = engine.add_media(p2, self.blue)
            c = engine.add_clip(p2, mb["id"], "V1", 0, 0, 2)
            engine.apply_effect(p2, c["id"], "flash", duration_s=0.6)
            out2 = os.path.join(d, "flash.mp4")
            engine.export_mp4(p2, out2, crf=12, preset="ultrafast")
            early = self._pixel(out2, 0.05)
            late = self._pixel(out2, 1.5)
            self.assertGreater(early[0], late[0] + 60)
            # 暗角：白画面四角暗于中心
            p3 = engine.new_project("vg", 160, 90, 10)
            mw = engine.add_media(p3, self.white)
            c3 = engine.add_clip(p3, mw["id"], "V1", 0, 0, 1.5)
            engine.apply_effect(p3, c3["id"], "vignette", amount=1.0)
            out3 = os.path.join(d, "vg.mp4")
            engine.export_mp4(p3, out3, crf=12, preset="ultrafast")
            corner = self._pixel(out3, 0.7, x=3, y=3)
            center3 = self._pixel(out3, 0.7)
            self.assertLess(corner[0], center3[0] - 40)
            # 模糊入场/抖动/缩放冲击：导出成功且时长对
            for name in ("blur_in", "shake", "zoom_punch"):
                engine.apply_effect(p3, c3["id"], name)
                outx = os.path.join(d, f"{name}.mp4")
                rx = engine.export_mp4(p3, outx, crf=16, preset="ultrafast")
                self.assertAlmostEqual(rx["duration"], 1.5, delta=0.2)

    def test_title_presets_export_visible(self):
        with tempfile.TemporaryDirectory() as d:
            p = engine.new_project("ttl", 320, 180, 10)
            mk = engine.add_media(p, self.black)
            engine.add_clip(p, mk["id"], "V1", 0, 0, 3)
            engine.apply_title_preset(p, "poster", text="大字报",
                                      start=0, duration=3)
            out = os.path.join(d, "poster.mp4")
            engine.export_mp4(p, out, crf=12, preset="ultrafast")
            self.assertGreater(self._bright(out, 1.5, 320, 180), 200)
            # 打字机：早期亮像素少于后期
            p2 = engine.new_project("tw", 320, 180, 10)
            mk2 = engine.add_media(p2, self.black)
            engine.add_clip(p2, mk2["id"], "V1", 0, 0, 3)
            engine.apply_title_preset(p2, "typewriter", text="打字机逐字出现",
                                      start=0, duration=3)
            out2 = os.path.join(d, "tw.mp4")
            engine.export_mp4(p2, out2, crf=12, preset="ultrafast")
            early = self._bright(out2, 0.15, 320, 180)
            late = self._bright(out2, 2.5, 320, 180)
            self.assertGreater(late, early + 50)
            # 逐字浮现同理
            p3 = engine.new_project("rv", 320, 180, 10)
            mk3 = engine.add_media(p3, self.black)
            engine.add_clip(p3, mk3["id"], "V1", 0, 0, 3)
            engine.apply_title_preset(p3, "reveal", text="逐字浮现效果",
                                      start=0, duration=3)
            out3 = os.path.join(d, "rv.mp4")
            engine.export_mp4(p3, out3, crf=12, preset="ultrafast")
            self.assertGreater(self._bright(out3, 2.5, 320, 180),
                               self._bright(out3, 0.1, 320, 180) + 50)

    def test_speaker_subtitle_ass_colors(self):
        p = engine.new_project("spk", 320, 180, 10)
        mk = engine.add_media(p, self.black)
        engine.add_clip(p, mk["id"], "V1", 0, 0, 3)
        s1 = engine.add_subtitle(p, "甲的话", 0, 1.4)
        s2 = engine.add_subtitle(p, "乙的话", 1.5, 1.4)
        for c, src in ((s1, "clipA"), (s2, "clipB")):
            c["asr_model"] = "small"
            c["asr_src_clip"] = src
            c["asr_seg"] = 0
        engine.subtitle_speaker_colors(p)
        with tempfile.TemporaryDirectory() as d:
            ass = engine._build_ass(p, d)
            with open(ass, encoding="utf-8") as f:
                content = f.read()
            # 白 + #FFD166 的 ASS 形式 &H0066D1FF
            self.assertIn("&H00FFFFFF", content)
            self.assertIn("&H0066D1FF", content)
            out = os.path.join(d, "spk.mp4")
            r = engine.export_mp4(p, out, crf=12, preset="ultrafast")
            self.assertTrue(r["verify"]["ok"])
            self.assertGreater(self._bright(out, 0.7, 320, 180), 20)


if __name__ == "__main__":
    unittest.main()
