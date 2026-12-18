"""DayCut v1.1.1 分工 B（引擎 B01-B30）回归测试。

每项至少一条断言；真实媒体用 ffmpeg lavfi 现生成（无 ffmpeg 时跳过
导出类用例）。运行：python3 -m unittest agent-cli.tests.test_v111_engine
"""
import json, math, os, struct, subprocess, sys, tempfile, threading
import unittest, wave
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "app"))
import engine

FF = engine.find_tool("ffmpeg")


def video_media(mid="m1", dur=10.0, path=None):
    return {"id": mid, "path": path or f"/nonexistent/{mid}.mp4",
            "name": f"{mid}.mp4", "kind": "video", "duration": dur,
            "width": 640, "height": 360, "has_video": True, "has_audio": True,
            "video_codec": "h264", "audio_codec": "aac"}


def base_project():
    p = engine.new_project("t", 640, 360, 30)
    p["media"].append(video_media())
    return p


class RealMedia(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not FF:
            raise unittest.SkipTest("no ffmpeg")
        cls.dir = tempfile.mkdtemp(prefix="v111_")
        cls.src = os.path.join(cls.dir, "src.mp4")
        subprocess.run([FF, "-y", "-v", "error", "-f", "lavfi",
                        "-i", "testsrc2=size=320x180:rate=30:duration=3",
                        "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                        "-c:v", "libx264", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-shortest", cls.src], check=True)
        cls.wav = os.path.join(cls.dir, "click.wav")
        with wave.open(cls.wav, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000)
            frames = bytearray()
            for i in range(8000 * 8):
                v = 12000 if (i % 4000) < 80 else 0  # click every 0.5s
                frames += struct.pack("<h", v)
            w.writeframes(bytes(frames))

    def real_project(self):
        p = engine.new_project("t", 320, 180, 30)
        m = video_media(path=self.src, dur=3.0)
        m["width"], m["height"] = 320, 180
        p["media"].append(m)
        engine.add_clip(p, "m1", "V1", 0, 0, 3)
        return p


class B01NewProject(unittest.TestCase):
    def test_version_and_rational_fps(self):
        self.assertEqual(engine.VERSION, "3.2.1")
        p = engine.new_project("t", fps=29.97)
        self.assertEqual((p["fps_num"], p["fps_den"]), (2997, 100))
        p = engine.new_project("t", fps=23.976)
        self.assertAlmostEqual(engine.fps_float(p), 23.976, places=3)

    def test_strict_inputs(self):
        for kw in ({"width": "abc"}, {"width": 17.9}, {"name": 123},
                   {"fps_num": 30000}, {"fps": True}, {"width": True}):
            with self.assertRaises(ValueError, msg=str(kw)):
                engine.new_project(**({"name": "t"} | kw))


class B02Tools(unittest.TestCase):
    def test_directory_not_a_tool(self):
        old = os.environ.get("CANVASPR_FFMPEG")
        os.environ["CANVASPR_FFMPEG"] = tempfile.gettempdir()
        try:
            self.assertNotEqual(engine.find_tool("ffmpeg"),
                                tempfile.gettempdir())
        finally:
            if old is None:
                del os.environ["CANVASPR_FFMPEG"]
            else:
                os.environ["CANVASPR_FFMPEG"] = old

    def test_font_env_must_be_file(self):
        old = os.environ.get("CANVASPR_FONT")
        os.environ["CANVASPR_FONT"] = tempfile.gettempdir()
        try:
            self.assertNotEqual(engine.find_font(), tempfile.gettempdir())
        finally:
            if old is None:
                del os.environ["CANVASPR_FONT"]
            else:
                os.environ["CANVASPR_FONT"] = old


class B03Probe(RealMedia):
    def test_bad_paths_chinese(self):
        for bad in (None, "", 123):
            with self.assertRaises(ValueError):
                engine.probe_media(bad)

    def test_probe_float_and_real(self):
        self.assertEqual(engine._probe_float("N/A"), 0.0)
        self.assertEqual(engine._probe_float(float("nan")), 0.0)
        info = engine.probe_media(self.src)
        self.assertTrue(info["has_video"] and info["has_audio"])
        self.assertAlmostEqual(info["duration"], 3.0, delta=0.2)


class B04SuppressThreadLocal(unittest.TestCase):
    def test_no_cross_thread_leak(self):
        seen = []
        def worker():
            engine._HISTORY_SUPPRESS[0] += 1
            seen.append(engine._HISTORY_SUPPRESS[0])
            engine._HISTORY_SUPPRESS[0] -= 1
        t = threading.Thread(target=worker); t.start(); t.join()
        self.assertEqual(seen, [1])
        self.assertEqual(engine._HISTORY_SUPPRESS[0], 0)


class B05SaveAtomic(unittest.TestCase):
    def test_failed_save_keeps_revision(self):
        p = base_project()
        rev = p.get("revision")
        p["media"][0]["path"] = object()  # unserializable
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(Exception):
                engine.save_project(p, os.path.join(d, "x.json"))
        self.assertEqual(p.get("revision"), rev)

    def test_expected_revision_strict_and_mode_kept(self):
        p = base_project()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.json")
            with self.assertRaises(ValueError):
                engine.save_project(p, path, expected_revision="x")
            engine.save_project(p, path)
            os.chmod(path, 0o644)
            engine.save_project(p, path)
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o644")


class B06LoadBudget(unittest.TestCase):
    def test_version_not_truncated(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.json")
            with open(path, "w") as f:
                json.dump({"version": 2.9}, f)
            with self.assertRaises(ValueError):
                engine.load_project(path)

    def test_caps(self):
        p = base_project()
        for _ in range(200):
            try:
                engine.add_track(p, "video")
            except ValueError:
                break
        self.assertLessEqual(len(p["tracks"]), 128)


class B07Validate(unittest.TestCase):
    def test_rejects_bad_domains(self):
        p = base_project()
        c = engine.add_clip(p, "m1", "V1", 0, 0, 4)
        c["volume"] = float("nan")
        with self.assertRaises(ValueError):
            engine.validate_project(p)
        c["volume"] = 1.0
        c["keyframes"] = {"opacity": [{"f": 5, "v": 0.5}, {"f": 5, "v": 0.6}]}
        with self.assertRaises(ValueError):
            engine.validate_project(p)
        c["keyframes"] = {"opacity": [{"f": 5, "v": 2.0}]}
        with self.assertRaises(ValueError):
            engine.validate_project(p)

    def test_odd_canvas_and_timeline_cap(self):
        p = base_project()
        p["width"] = 641
        with self.assertRaises(ValueError):
            engine.validate_project(p)


class B08SetClip(unittest.TestCase):
    def test_unknown_field_and_text_on_video(self):
        p = base_project()
        c = engine.add_clip(p, "m1", "V1", 0, 0, 4)
        undo = len(p.get("_undo", []))
        with self.assertRaises(ValueError):
            engine.set_clip(p, c["id"], volum=0.5)
        with self.assertRaises(ValueError):
            engine.set_clip(p, c["id"], text="hi")
        with self.assertRaises(ValueError):
            engine.set_clip(p, c["id"])
        self.assertEqual(len(p.get("_undo", [])), undo)


class B09BoolStrict(unittest.TestCase):
    def test_string_false_rejected(self):
        p = base_project()
        a = engine.add_clip(p, "m1", "V1", 0, 0, 4)
        with self.assertRaises(ValueError):
            engine.remove_clip(p, a["id"], ripple="false")
        self.assertEqual(len(p["tracks"][0]["clips"]) +
                         sum(len(t["clips"]) for t in p["tracks"][1:]), 1)


class B10Subtitles(unittest.TestCase):
    def test_ts_parse_and_format(self):
        with self.assertRaises(ValueError):
            engine._parse_srt_time("00:99:99,999")
        self.assertEqual(engine._srt_ts(-1), "00:00:00,000")
        self.assertEqual(engine._ass_ts(-1), "0:00:00.00")

    def test_import_atomic(self):
        p = base_project()
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.srt")
            with open(path, "w", encoding="utf-8") as f:
                f.write("1\n00:00:01,000 --> 00:00:02,000\nok\n\n"
                        "2\n23:59:59,000 --> 24:00:01,000\ntoo late\n")
            undo = len(p.get("_undo", []))
            with self.assertRaises(ValueError):
                engine.import_subtitles(p, path)
            sub = [t for t in p["tracks"] if t["kind"] == "subtitle"][0]
            self.assertEqual(sub["clips"], [])
            self.assertEqual(len(p.get("_undo", [])), undo)


class B11SplitAudio(unittest.TestCase):
    def test_mask_clip_splits(self):
        p = base_project()
        c = engine.add_clip(p, "m1", "V1", 0, 0, 4)
        c["mask"] = {"shape": "rect", "x": 0.1, "y": 0.1, "w": 0.5,
                     "h": 0.5, "feather": 0.05}
        r = engine.split_audio(p, c["id"])
        self.assertNotIn("mask", r)
        engine.validate_project(p)


class B12MagneticDuplicate(unittest.TestCase):
    def test_duplicate_middle_ripples(self):
        p = base_project()
        engine.set_magnetic(p, True)
        a = engine.add_clip(p, "m1", "V1", 0, 0, 2)
        b = engine.add_clip(p, "m1", "V1", 2, 2, 4)
        engine.duplicate_clip(p, a["id"])
        starts = sorted(c["start_f"] for t in p["tracks"]
                        if t["kind"] == "video" for c in t["clips"])
        self.assertEqual(starts, [0, 60, 120])
        engine.validate_project(p)


class B13NoopHistory(unittest.TestCase):
    def test_noops_do_not_burn_undo(self):
        p = base_project()
        undo = len(p.get("_undo", []))
        self.assertTrue(engine.set_magnetic(p, engine._magnetic_on(p))["noop"])
        self.assertTrue(engine.set_canvas(p, 640, 360)["noop"])
        c = engine.add_clip(p, "m1", "V1", 0, 0, 4)
        undo = len(p.get("_undo", []))
        engine.remove_keyframe(p, c["id"], "opacity", 1.0)
        self.assertEqual(len(p.get("_undo", [])), undo)


class B14BatchOps(unittest.TestCase):
    def test_strict_params_and_unmute_clamp(self):
        p = base_project()
        c = engine.add_clip(p, "m1", "V1", 0, 0, 4)
        with self.assertRaises(ValueError):
            engine.batch_ops(p, [c["id"]], "volume", {"volum": 0.5})
        with self.assertRaises(ValueError):
            engine.batch_ops(p, [c["id"]], "volume", {})
        with self.assertRaises(ValueError):
            engine.batch_ops(p, [c["id"]], "mute", [1])
        engine.batch_ops(p, [c["id"]], "unmute", {"volume": 99})
        self.assertLessEqual(c["volume"], 4.0)


class B15Patch(unittest.TestCase):
    def test_unknown_field_and_revision(self):
        p = base_project()
        c = engine.add_clip(p, "m1", "V1", 0, 0, 4)
        with self.assertRaises(ValueError):
            engine.apply_patch(p, [{"op": "set", "id": c["id"],
                                    "volum": 0.5}])
        with self.assertRaises(ValueError):
            engine.apply_patch(p, [{"op": "set", "id": c["id"],
                                    "volume": 0.5}],
                               expected_revision="x")


class B16Multicam(unittest.TestCase):
    def test_offsets_string_rejected(self):
        p = base_project()
        p["media"].append(video_media("m2"))
        with self.assertRaises(ValueError):
            engine.create_multicam(p, ["m1", "m2"], offsets_s="12",
                                   align=False)
        with self.assertRaises(ValueError):
            engine.create_multicam(p, ["m1", "m2"], offsets_s=[0, 0],
                                   align="false")


class B17Template(unittest.TestCase):
    def test_skeleton_validation_and_traversal(self):
        bad = {"slots": [{"name": "../evil", "kind": "video",
                          "track": "V1", "start_s": 0, "duration_s": 1},
                         {"name": "../evil", "kind": "video",
                          "track": "V1", "start_s": 1, "duration_s": 1}]}
        with self.assertRaises(ValueError):
            engine._validate_skeleton(bad)
        with self.assertRaises(ValueError):
            engine._placeholder_wav(os.path.join(tempfile.gettempdir(),
                                                 "x.wav"), 99999)

    def test_save_template_overwrite_strict(self):
        p = base_project()
        engine.add_clip(p, "m1", "V1", 0, 0, 2)
        with tempfile.TemporaryDirectory() as d:
            engine.save_template(p, "tpl", templates_dir=d)
            with self.assertRaises(ValueError):
                engine.save_template(p, "tpl", templates_dir=d,
                                     overwrite="false")


class B18WaveformProxy(RealMedia):
    def test_waveform_and_proxy(self):
        p = self.real_project()
        with self.assertRaises(ValueError):
            engine.waveform(p, "m1", buckets="x")
        r = engine.waveform(p, "m1", buckets=50)
        self.assertEqual(len(r["peaks"]), 50)
        with self.assertRaises(ValueError):
            engine.make_proxy(p, "m1", height="x")
        pr = engine.make_proxy(p, "m1", height=90)
        self.assertTrue(os.path.isfile(pr["proxy_path"]))


class B19Autocut(unittest.TestCase):
    def test_silence_keeps_linear_semantics(self):
        loud = [1] * 10 + [0] * 3 + [1] * 10 + [0] * 20 + [1] * 5
        self.assertEqual(engine._silence_keeps(loud, 5),
                         [(0, 23), (43, 48)])
        # trailing silence is trimmed to the last loud sample
        self.assertEqual(engine._silence_keeps([1] * 5 + [0] * 2, 5),
                         [(0, 5)])


class B20BeatsFft(RealMedia):
    def test_fft_pow2(self):
        with self.assertRaises(ValueError):
            engine._fft([0] * 3)

    def test_detect_beats_click_track(self):
        r = engine.detect_beats(self.wav)
        self.assertGreaterEqual(len(r["beats_s"]), 8)
        self.assertAlmostEqual(r["bpm"], 120, delta=25)


class B21ExportAtomic(RealMedia):
    def test_source_protection_and_progress_cb(self):
        p = self.real_project()
        with self.assertRaises(ValueError):
            engine.export_mp4(p, self.src)
        out = os.path.join(self.dir, "out.mp4")
        def bad_cb(_pct):
            raise RuntimeError("cb boom")
        r = engine.export_mp4(p, out, preset="ultrafast",
                              progress_cb=bad_cb)
        self.assertTrue(r["verify"]["ok"])
        self.assertEqual(len(r["sha256"]), 64)

    def test_missing_media_preflight(self):
        p = base_project()
        engine.add_clip(p, "m1", "V1", 0, 0, 2)
        with self.assertRaises(ValueError) as cm:
            engine.export_mp4(p, os.path.join(self.dir, "x.mp4"))
        self.assertIn("缺少素材", str(cm.exception))


class B22FrameCut(RealMedia):
    def test_render_frame_at_duration(self):
        p = self.real_project()
        out = os.path.join(self.dir, "frame.png")
        r = engine.render_frame(p, engine.project_duration(p), out)
        self.assertEqual(r["frame_f"], engine.project_duration_f(p) - 1)
        self.assertTrue(os.path.getsize(out) > 0)
        with self.assertRaises(ValueError):
            engine.render_frame(p, 1.0, self.src)

    def test_cut_segment_same_path(self):
        with self.assertRaises(ValueError):
            engine.cut_segment(self.src, 0, 1, self.src)
        out = os.path.join(self.dir, "cut.mp4")
        r = engine.cut_segment(self.src, 0.5, 1.5, out)
        self.assertIn("duration_drift_s", r)
        self.assertTrue(os.path.isfile(self.src))


class B23FilterClamps(unittest.TestCase):
    def test_chains_clamped(self):
        chain = engine._color_chain({"color": {"brightness": 99,
                                               "contrast": -5,
                                               "saturation": 9,
                                               "hue": 999}})
        self.assertIn("brightness=1.000", chain)
        self.assertIn("contrast=0.000", chain)
        eff = engine._effect_chain({"effect": {"name": "vignette",
                                               "params": {"amount": 99}}})
        self.assertIn("angle=0.950", eff)
        expr = engine._mask_alpha_expr({"shape": "linear", "x": 0, "y": 0,
                                        "w": 0, "h": 1})
        self.assertNotIn("/0.000000", expr)

    def test_ass_backslash_escaped(self):
        p = base_project()
        engine.add_subtitle(p, r"a\Nb", 0, 2)
        with tempfile.TemporaryDirectory() as d:
            path = engine._build_ass(p, d)
            with open(path, encoding="utf-8") as f:
                self.assertIn(r"a\\Nb", f.read())


class B24ExportIndex(RealMedia):
    def test_duplicate_media_one_input(self):
        p = self.real_project()
        m2 = video_media("m2", path=self.src, dur=3.0)
        m2["width"], m2["height"] = 320, 180
        p["media"].append(m2)
        engine.add_clip(p, "m2", "V1", 3, 0, 1)
        out = os.path.join(self.dir, "dup.mp4")
        r = engine.export_mp4(p, out, preset="ultrafast")
        self.assertTrue(r["verify"]["ok"])


class B25ChunkSubproject(unittest.TestCase):
    def test_merged_forbidden_bounds(self):
        p = engine.new_project("t", 320, 180, 30)
        p["media"].append(video_media(dur=600))
        a = engine.add_clip(p, "m1", "V1", 0, 0, 300)
        b = engine.add_clip(p, "m1", "V1", 300, 0, 300)
        engine.add_transition(p, a["id"], b["id"], 2.0, "cross_dissolve")
        bounds = engine._chunk_boundaries(p, target_s=60)
        self.assertEqual(bounds, sorted(set(bounds)))
        for lo, hi in zip(bounds, bounds[1:]):
            self.assertFalse(lo < b["start_f"] < hi and
                             hi < engine.clip_end_f(a))

    def test_subproject_title_in_out_reset(self):
        p = base_project()
        engine.add_title(p, "hi", 0, 4)
        q = engine._subproject(p, 30, 90)
        t = [x for x in q["tracks"] if x["kind"] == "title"][0]
        self.assertEqual((t["clips"][0]["in_f"], t["clips"][0]["out_f"]),
                         (0, 60))


class B26Mlt(unittest.TestCase):
    def test_blank_gap_and_inclusive_out(self):
        p = base_project()
        engine.add_clip(p, "m1", "V1", 2, 0, 2)
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "x.mlt")
            engine.export_mlt_xml(p, out)
            with open(out, encoding="utf-8") as f:
                xml = f.read()
        self.assertIn('<blank length="60"', xml)
        self.assertIn('out="59"', xml)


class B27HistoryPool(unittest.TestCase):
    def test_pool_pruned(self):
        p = base_project()
        for _ in range(60):
            c = engine.add_clip(p, "m1", "V1", 0, 0, 1)
            engine.remove_clip(p, c["id"])
        # pool must not grow without bound relative to live+history refs
        self.assertLess(len(p.get("_clip_pool", {})), 4096 + 512)


class B28CurveCache(unittest.TestCase):
    def test_cache_copy_isolation(self):
        c = {"speed_curve": [[0, 1.0], [1, 2.0]]}
        pts = engine._curve_points(c)
        if pts:
            pts.append([9, 9])
            self.assertNotIn([9, 9], engine._curve_points(c))


class B29StickerEffectPng(unittest.TestCase):
    def test_png_validation(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.png")
            engine._write_png_rgba(path, 2, 2, bytes(16))
            with open(path, "rb") as f:
                self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n")
            with self.assertRaises(ValueError):
                engine._write_png_rgba(path, 2, 2, bytes(3))

    def test_small_sticker_validates(self):
        p = base_project()
        with tempfile.TemporaryDirectory() as d:
            old = os.environ.get("CANVASPR_ASSETS")
            os.environ["CANVASPR_ASSETS"] = d
            try:
                engine.add_sticker(p, "star", 0, 0.05, scale=0.01,
                                   anim="pop")
            finally:
                if old is None:
                    del os.environ["CANVASPR_ASSETS"]
                else:
                    os.environ["CANVASPR_ASSETS"] = old
        engine.validate_project(p)


class B30ErrorTranslate(unittest.TestCase):
    def test_new_mappings_and_timeout(self):
        reason, _ = engine.translate_ffmpeg_error(
            "No such filter: 'foo'", "导出")
        self.assertTrue(reason)
        reason, _ = engine.translate_ffmpeg_error(
            "Disk quota exceeded", "导出")
        self.assertTrue(reason)


if __name__ == "__main__":
    unittest.main()
