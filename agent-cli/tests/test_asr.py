"""DayCut 本地 ASR 字幕单元测试（v0.5）。

覆盖：无模型/无二进制时 detect 与中文报错、环境变量手动配置不被
覆盖、whisper -ojf 解析器（喂假识别输出）、断句合并/拆分、
字幕落轨一次撤销、cut 区间计算与波纹拼接、下载断点续传与
sha256 校验。真识别冒烟单独脚本跑（需模型，不进单测）。
"""
import hashlib, http.server, json, os, sys, tempfile, threading
import unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "app"))
import engine
import asr


def video_media(mid="m1", dur=12.0):
    return {"id": mid, "path": f"/nonexistent/{mid}.mp4",
            "name": f"{mid}.mp4", "kind": "video", "duration": dur,
            "width": 640, "height": 360, "has_video": True,
            "has_audio": True, "video_codec": "h264",
            "audio_codec": "aac"}


class EnvGuard(unittest.TestCase):
    """隔离 ASR 相关环境变量与数据目录，互不污染。"""

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in (
            "CANVASPR_ASR_BIN", "CANVASPR_ASR_MODEL",
            "CANVASPR_DATA_DIR", "CANVASPR_ASR_DOWNLOAD_BASE",
            "DAYCUT_OPENASR_BIN", "CANVASPR_OPENASR_BIN")}
        self.tmp = tempfile.mkdtemp(prefix="daycut-asr-test-")
        os.environ["CANVASPR_DATA_DIR"] = self.tmp
        for k in ("CANVASPR_ASR_BIN", "CANVASPR_ASR_MODEL",
                  "CANVASPR_ASR_DOWNLOAD_BASE", "DAYCUT_OPENASR_BIN",
                  "CANVASPR_OPENASR_BIN"):
            os.environ.pop(k, None)
        asr._version_cache.clear()

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        asr._version_cache.clear()

    def fake_binary(self):
        path = os.path.join(self.tmp, "whisper-cli")
        with open(path, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho 'whisper.cpp version: 1.9.6'\n")
        os.chmod(path, 0o755)
        return path

    def fake_model(self, name="ggml-small-q5_1.bin"):
        os.makedirs(asr.model_dir(), exist_ok=True)
        path = os.path.join(asr.model_dir(), name)
        with open(path, "wb") as f:
            f.write(b"fake-model")
        return path


class Detect(EnvGuard):
    def test_no_binary_no_model_guide(self):
        st = asr.detect()
        self.assertFalse(st["ok"])
        self.assertEqual(st["state"], "no_binary")
        self.assertIn("whisper-cli", st["message"])
        self.assertIn("一键下载", st["guide"]["model_text"])
        self.assertEqual(st["default_model"], "small-q5_1")
        cat = {c["name"]: c for c in st["catalog"]}
        self.assertEqual(cat["small-q5_1"]["bytes"], 190085487)
        self.assertFalse(cat["small-q5_1"]["installed"])

    def test_binary_only_no_model(self):
        os.environ["CANVASPR_ASR_BIN"] = self.fake_binary()
        st = asr.detect()
        self.assertEqual(st["state"], "no_model")
        self.assertEqual(st["binary_version"], "1.9.6")
        self.assertEqual(st["binary_source"], "env")

    def test_ready_auto_model_in_data_dir(self):
        os.environ["CANVASPR_ASR_BIN"] = self.fake_binary()
        self.fake_model()
        st = asr.detect()
        self.assertTrue(st["ok"], st)
        self.assertEqual(st["state"], "ready")
        self.assertEqual(st["model_name"], "small-q5_1")
        self.assertEqual(st["model_source"], "auto")

    def test_env_invalid_not_overwritten(self):
        # 手动配置指向不存在路径：报错，不悄悄改用自动探测结果
        self.fake_model()
        os.environ["CANVASPR_ASR_BIN"] = self.fake_binary()
        os.environ["CANVASPR_ASR_MODEL"] = "/nonexistent/model.bin"
        st = asr.detect()
        self.assertFalse(st["ok"])
        self.assertEqual(st["state"], "env_invalid")
        self.assertIn("CANVASPR_ASR_MODEL", st["message"])
        self.assertIn("不会被自动探测覆盖", st["message"])

    def test_env_bin_directory(self):
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(bindir)
        exe = os.path.join(bindir, "whisper-cli")
        with open(exe, "w") as f:
            f.write("#!/bin/sh\necho 'whisper.cpp version: 1.9.6'\n")
        os.chmod(exe, 0o755)
        os.environ["CANVASPR_ASR_BIN"] = bindir
        self.assertEqual(asr.detect()["binary"], exe)

    def test_ensure_model_is_guide_only(self):
        info = asr.ensure_model()
        self.assertFalse(info["ready"])
        self.assertTrue(info["need_model"])
        self.assertEqual(info["model"]["size_mb"], 181.3)
        self.assertTrue(info["model"]["dest"].endswith(
            "ggml-small-q5_1.bin"))
        self.assertIn("huggingface.co", info["model"]["url"])
        # 只给引导：不产生任何下载文件
        self.assertFalse(os.path.exists(info["model"]["dest"]))

    def test_ensure_model_unknown(self):
        with self.assertRaises(asr.ASRError):
            asr.ensure_model("large-v3")

    def test_transcribe_errors_chinese(self):
        with self.assertRaises(asr.ASRError) as cm:
            asr.transcribe("/nonexistent/x.mp4")
        self.assertIn("不存在", str(cm.exception))
        media = os.path.join(self.tmp, "a.wav")
        with open(media, "wb") as f:
            f.write(b"RIFF")
        with self.assertRaises(asr.ASRError) as cm:
            asr.transcribe(media, language="中文")
        self.assertIn("语言代码", str(cm.exception))
        with self.assertRaises(asr.ASRError) as cm:
            asr.transcribe(media)  # 无二进制/模型
        self.assertIn("whisper-cli", str(cm.exception))


FAKE_JSON = {
    "transcription": [
        {"offsets": {"from": 0, "to": 1640}, "text": " 对我做了介绍",
         "tokens": [
             {"text": "[_BEG_]", "offsets": {"from": 0, "to": 0},
              "p": 0.9},
             {"text": "对", "offsets": {"from": 30, "to": 200},
              "p": 0.5},
             {"text": "我", "offsets": {"from": 340, "to": 400},
              "p": 0.99}]},
        {"offsets": {"from": 1640, "to": 1640}, "text": " 那么",
         "tokens": [{"text": "那",
                     "offsets": {"from": 1640, "to": 1900}, "p": 0.8}]},
        {"offsets": {"from": 2000, "to": 3000}, "text": "   ",
         "tokens": []},
    ]}


class Parser(unittest.TestCase):
    def test_parse_full_json(self):
        segs = asr.parse_whisper_json(json.dumps(FAKE_JSON))
        self.assertEqual(len(segs), 2)  # 空文本段丢弃
        self.assertEqual(segs[0]["text"], "对我做了介绍")
        self.assertEqual((segs[0]["start"], segs[0]["end"]), (0.0, 1.64))
        # 特殊 token 过滤，词级时间戳保留
        self.assertEqual([t["text"] for t in segs[0]["tokens"]],
                         ["对", "我"])
        self.assertEqual(segs[0]["tokens"][0]["start"], 0.03)
        # end<=start 用 token 末尾修复
        self.assertEqual(segs[1]["end"], 1.9)

    def test_parse_garbage_chinese(self):
        for bad in ("not json", "{}", '{"transcription": {}}'):
            with self.assertRaises(asr.ASRError):
                asr.parse_whisper_json(bad)


class Normalize(unittest.TestCase):
    def test_merge_short(self):
        segs = [
            {"start": 0.0, "end": 0.5, "text": "好", "tokens": []},
            {"start": 0.7, "end": 2.5, "text": "我们开始吧", "tokens": []},
        ]
        out = asr.normalize_segments(segs)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["text"], "好我们开始吧")
        self.assertEqual((out[0]["start"], out[0]["end"]), (0.0, 2.5))

    def test_no_merge_across_sentence_end_or_gap(self):
        segs = [
            {"start": 0.0, "end": 0.5, "text": "好。", "tokens": []},
            {"start": 0.6, "end": 2.5, "text": "我们开始吧", "tokens": []},
            {"start": 5.0, "end": 5.4, "text": "嗯", "tokens": []},
            {"start": 8.0, "end": 10.0, "text": "下一句", "tokens": []},
        ]
        out = asr.normalize_segments(segs)
        self.assertEqual([s["text"] for s in out],
                         ["好。", "我们开始吧", "嗯", "下一句"])
        # 短条目最短展示时长不侵占下一条
        self.assertGreaterEqual(out[2]["end"] - out[2]["start"], 0.9)
        self.assertLessEqual(out[2]["end"], out[3]["start"])

    def test_split_sentence_and_long(self):
        long_text = ("第一句话说完了。第二句话继续说，"
                     "而且这一句特别特别长，需要按标点拆开才看得清，"
                     "不然字幕会糊满整个屏幕下沿。")
        segs = [{"start": 0.0, "end": 12.0, "text": long_text,
                 "tokens": []}]
        out = asr.normalize_segments(segs)
        self.assertGreaterEqual(len(out), 3)
        self.assertEqual(out[0]["text"], "第一句话说完了。")
        for s in out:
            self.assertLessEqual(len(s["text"]), 42)
            self.assertLessEqual(s["end"] - s["start"], 7.0)
        # 时间单调不重叠、标点保留
        for a, b in zip(out, out[1:]):
            self.assertLessEqual(a["end"], b["start"] + 0.001)
        self.assertIn("。", "".join(s["text"] for s in out))

    def test_split_uses_token_times(self):
        text = "前半句说完了，后半句接着说下去吧"
        tokens = [{"start": i * 0.5, "end": i * 0.5 + 0.5, "text": ch}
                  for i, ch in enumerate(text)]
        segs = [{"start": 0.0, "end": 8.0, "text": text,
                 "tokens": tokens}]
        out = asr.normalize_segments(segs, max_chars=10)
        self.assertEqual(len(out), 2)
        # 拆分点在逗号后（第 7 字），token 时间 = 3.5s
        self.assertAlmostEqual(out[0]["end"], 3.5, places=2)


class ProjectBase(unittest.TestCase):
    def setUp(self):
        self.p = engine.new_project("t", 640, 360, 30)
        self.p["media"].append(video_media())
        self.clip = engine.add_clip(self.p, "m1", "V1", 0, 0, 12)
        engine.add_subtitle(self.p, "第一句", 0, 4)
        engine.add_subtitle(self.p, "第二句要删掉", 4, 4)
        engine.add_subtitle(self.p, "第三句", 8, 4)


class ApplySegments(ProjectBase):
    def plan(self):
        return {"segments": [
                    {"index": 1, "start": 0.0, "end": 2.0,
                     "text": "识别一", "source_start": 0.0,
                     "source_end": 2.0},
                    {"index": 2, "start": 2.0, "end": 4.5,
                     "text": "识别二", "source_start": 2.0,
                     "source_end": 4.5}],
                "model": "small-q5_1", "clip_id": self.clip["id"],
                "media_id": "m1"}

    def test_apply_and_one_undo(self):
        before = len(asr.subtitle_segments(self.p))
        r = asr.apply_segments_to_project(self.p, self.plan())
        self.assertEqual(r["added_count"], 2)
        subs = asr.subtitle_segments(self.p)
        self.assertEqual(len(subs), before + 2)
        asr_subs = [s for s in subs if s["asr"]]
        self.assertEqual([s["text"] for s in asr_subs],
                         ["识别一", "识别二"])
        # 一次撤销全撤掉
        engine.undo(self.p)
        self.assertEqual(len(asr.subtitle_segments(self.p)), before)

    def test_replace_only_asr(self):
        asr.apply_segments_to_project(self.p, self.plan())
        r = asr.apply_segments_to_project(self.p, self.plan(),
                                          replace=True)
        self.assertEqual(len(r["removed"]), 2)
        texts = [s["text"] for s in asr.subtitle_segments(self.p)]
        self.assertIn("第一句", texts)          # 手写字幕不动
        self.assertEqual(texts.count("识别一"), 1)


class CutRanges(ProjectBase):
    def test_plan_by_index(self):
        plan = asr.plan_cut_ranges(self.p, delete_segments=[2])
        self.assertEqual(plan["ranges"],
                         [{"start": 4.0, "end": 8.0,
                           "start_f": 120, "end_f": 240}])
        self.assertEqual(plan["delete_seconds"], 4.0)

    def test_plan_merge_and_pad(self):
        plan = asr.plan_cut_ranges(self.p, delete_segments=[1, 2],
                                   pad=0.5)
        self.assertEqual(len(plan["ranges"]), 1)
        self.assertEqual(plan["ranges"][0]["start"], 0.0)
        self.assertEqual(plan["ranges"][0]["end"], 8.5)

    def test_plan_by_text_and_errors(self):
        plan = asr.plan_cut_ranges(self.p, delete_texts=["要删掉"])
        self.assertEqual(plan["picked"][0]["index"], 2)
        with self.assertRaises(asr.ASRError):
            asr.plan_cut_ranges(self.p, delete_segments=[9])
        with self.assertRaises(asr.ASRError):
            asr.plan_cut_ranges(self.p, delete_texts=["不存在的文字"])
        with self.assertRaises(asr.ASRError):
            asr.plan_cut_ranges(self.p)

    def test_plan_keep_ranges(self):
        plan = asr.plan_cut_ranges(self.p,
                                   keep_ranges=[(4.0, 8.0)])
        self.assertEqual([(r["start"], r["end"])
                          for r in plan["ranges"]],
                         [(0.0, 4.0), (8.0, 12.0)])


class CutByTranscript(ProjectBase):
    def test_delete_sentence_ripples_all(self):
        # A1 配乐同位置，验证全轨同步波纹
        engine.add_clip(self.p, "m1", "A1", 0, 0, 12)
        magnetic_before = self.p.get("magnetic")
        r = asr.cut_by_transcript(self.p, delete_segments=[2])
        self.assertEqual(r["duration_before_s"], 12.0)
        self.assertEqual(r["duration_after_s"], 8.0)
        self.assertEqual(self.p.get("magnetic"), magnetic_before)
        v1 = sorted([c for t in self.p["tracks"] if t["id"] == "V1"
                     for c in t["clips"]],
                    key=lambda c: c["start_f"])
        self.assertEqual(len(v1), 2)
        self.assertEqual(v1[0]["start_f"], 0)
        self.assertEqual(v1[1]["start_f"], 120)   # 4s 处拼接
        self.assertEqual(v1[1]["in_f"], 240)      # 源 8s 接上
        a1 = [c for t in self.p["tracks"] if t["id"] == "A1"
              for c in t["clips"]]
        self.assertEqual(len(a1), 2)
        subs = asr.subtitle_segments(self.p)
        self.assertEqual([(s["text"], s["start"]) for s in subs],
                         [("第一句", 0.0), ("第三句", 4.0)])
        engine.validate_project(self.p)

    def test_one_undo_restores(self):
        asr.cut_by_transcript(self.p, delete_segments=[2])
        engine.undo(self.p)
        self.assertEqual(engine.project_duration(self.p), 12.0)
        self.assertEqual(len(asr.subtitle_segments(self.p)), 3)

    def test_delete_two_sentences(self):
        r = asr.cut_by_transcript(self.p, delete_segments=[1, 3])
        self.assertEqual(r["duration_after_s"], 4.0)
        subs = asr.subtitle_segments(self.p)
        self.assertEqual([(s["text"], s["start"]) for s in subs],
                         [("第二句要删掉", 0.0)])

    def test_no_ripple_leaves_gap(self):
        r = asr.cut_by_transcript(self.p, delete_segments=[2],
                                  ripple=False)
        self.assertEqual(r["duration_after_s"], 12.0)
        subs = asr.subtitle_segments(self.p)
        self.assertEqual(subs[1]["start"], 8.0)


class Download(EnvGuard):
    def serve(self, payload):
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                rng = self.headers.get("Range")
                if rng:
                    start = int(rng.split("=")[1].split("-")[0])
                    body = payload[start:]
                    self.send_response(206)
                    self.send_header("Content-Range",
                                     f"bytes {start}-{len(payload)-1}"
                                     f"/{len(payload)}")
                else:
                    body = payload
                    self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/m.bin"

    def test_resume_and_sha(self):
        payload = b"x" * 100000
        digest = hashlib.sha256(payload).hexdigest()
        url = self.serve(payload)
        dest = os.path.join(self.tmp, "m.bin")
        with open(dest + ".part", "wb") as f:
            f.write(payload[:40000])   # 已下 40%，断点续传
        progress = []
        r = asr._download_file(url, dest, len(payload), digest,
                               progress_cb=progress.append)
        self.assertFalse(r["cached"])
        with open(dest, "rb") as f:
            self.assertEqual(f.read(), payload)
        self.assertEqual(progress[-1]["pct"], 100.0)
        # 已存在且校验通过：不重复下载
        r2 = asr._download_file(url, dest, len(payload), digest)
        self.assertTrue(r2["cached"])

    def test_sha_mismatch_deletes_part(self):
        payload = b"y" * 1000
        url = self.serve(payload)
        dest = os.path.join(self.tmp, "bad.bin")
        with self.assertRaises(asr.ASRError) as cm:
            asr._download_file(url, dest, len(payload), "0" * 64)
        self.assertIn("校验失败", str(cm.exception))
        self.assertFalse(os.path.exists(dest))
        self.assertFalse(os.path.exists(dest + ".part"))

    def test_download_model_unknown(self):
        with self.assertRaises(asr.ASRError):
            asr.download_model("large")



class OpenASRBorrow(EnvGuard):
    """OpenASR 借鉴：说话人 SRT 往返、口播稿对轴、后端探测。"""

    def test_speaker_prefix_forms(self):
        self.assertEqual(asr.parse_speaker_prefix("[SPEAKER_01] 你好"),
                         (1, "你好"))
        self.assertEqual(asr.parse_speaker_prefix("SPEAKER_00: 世界"),
                         (0, "世界"))
        self.assertEqual(asr.parse_speaker_prefix("说话人2：第二位"),
                         (1, "第二位"))
        self.assertEqual(asr.parse_speaker_prefix("普通字幕"),
                         (None, "普通字幕"))

    def test_speaker_srt_roundtrip(self):
        segs = [{"start": 0.0, "end": 1.5, "text": "你好", "speaker": 0},
                {"start": 2.0, "end": 3.0, "text": "世界", "speaker": 1},
                {"start": 3.5, "end": 4.0, "text": "无标记", "speaker": None}]
        text = asr.segments_to_srt(segs, speaker_labels=True)
        self.assertIn("[SPEAKER_00] 你好", text)
        self.assertIn("[SPEAKER_01] 世界", text)
        back = asr.parse_srt_text(text)
        self.assertEqual([(s["text"], s["speaker"]) for s in back],
                         [("你好", 0), ("世界", 1), ("无标记", None)])
        plain = asr.segments_to_srt(segs, speaker_labels=False)
        self.assertNotIn("SPEAKER", plain)

    def test_engine_speaker_srt_export_import(self):
        p = engine.new_project("t")
        c = engine.add_subtitle(p, "你好", 0, 2); c["speaker"] = 1
        c2 = engine.add_subtitle(p, "世界", 2, 2); c2["speaker"] = 0
        out = os.path.join(self.tmp, "spk.srt")
        r = engine.export_srt(p, out, speaker_labels=True)
        self.assertEqual(r["speaker_entries"], 2)
        p2 = engine.new_project("t2")
        engine.import_subtitles(p2, out)
        clips = [x for x in p2["tracks"]
                 if x["kind"] == "subtitle"][0]["clips"]
        self.assertEqual([(c["text"], c.get("speaker"),
                           c.get("speaker_label")) for c in clips],
                         [("你好", 1, "SPEAKER_01"),
                          ("世界", 0, "SPEAKER_00")])

    def _fake_asr_segments(self, text="你好世界这是口播测试", step=0.4):
        return [{"start": 0.0, "end": step * len(text), "text": text,
                 "tokens": [{"start": i * step, "end": (i + 1) * step,
                             "text": ch}
                            for i, ch in enumerate(text)]}]

    def test_align_manuscript_exact(self):
        r = asr.align_manuscript("你好，世界！\n这是口播测试。",
                                 self._fake_asr_segments())
        self.assertEqual(r["coverage"], 1.0)
        self.assertEqual([s["text"] for s in r["segments"]],
                         ["你好，世界！", "这是口播测试。"])
        self.assertAlmostEqual(r["segments"][0]["start"], 0.0)
        self.assertAlmostEqual(r["segments"][0]["end"], 1.6)
        self.assertAlmostEqual(r["segments"][1]["start"], 1.6)
        self.assertAlmostEqual(r["segments"][1]["end"], 4.0)

    def test_align_manuscript_asr_errors_and_speaker(self):
        # ASR 把「口播」听成「口波」：稿子文本为准，时间仍对上
        r = asr.align_manuscript(
            "说话人1：你好世界。\n说话人2：这是口播测试。",
            self._fake_asr_segments("你好世界这是口波测试"))
        self.assertGreater(r["coverage"], 0.8)
        self.assertEqual([s["speaker"] for s in r["segments"]], [0, 1])
        self.assertIn("口播", r["segments"][1]["text"])

    def test_align_manuscript_mismatch_rejected(self):
        with self.assertRaises(asr.ASRError) as cm:
            asr.align_manuscript("完全无关的另一篇稿子内容在这里",
                                 self._fake_asr_segments())
        self.assertIn("对不上", str(cm.exception))
        with self.assertRaises(asr.ASRError):
            asr.align_manuscript("  \n ", self._fake_asr_segments())

    def test_normalize_keeps_speaker_and_no_cross_merge(self):
        segs = [{"start": 0.0, "end": 0.5, "text": "好", "speaker": 0,
                 "tokens": []},
                {"start": 0.6, "end": 1.1, "text": "的", "speaker": 1,
                 "tokens": []}]
        out = asr.normalize_segments(segs)
        self.assertEqual([s["speaker"] for s in out], [0, 1])

    def test_openasr_detect_env_and_missing(self):
        os.environ.pop("DAYCUT_OPENASR_BIN", None)
        st = asr.openasr_status()
        self.assertIn("available", st)
        fake = os.path.join(self.tmp, "openasr")
        with open(fake, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(fake, 0o755)
        os.environ["DAYCUT_OPENASR_BIN"] = fake
        try:
            st = asr.openasr_status()
            self.assertTrue(st["available"])
            self.assertEqual(st["source"], "env")
            os.environ["DAYCUT_OPENASR_BIN"] = "/nonexistent/openasr"
            st = asr.openasr_status()
            self.assertFalse(st["available"])
            self.assertIn("不存在", st["error"])
            with self.assertRaises(asr.ASRError):
                asr._run_openasr(["transcribe", "x.wav"], timeout=5)
        finally:
            os.environ.pop("DAYCUT_OPENASR_BIN", None)

    def test_plan_align_builtin_and_apply_speaker(self):
        p = engine.new_project("t")
        p["media"] = [video_media("m1", dur=10.0)]
        orig = asr.transcribe_full
        asr.transcribe_full = lambda *a, **k: {
            "segments": self._fake_asr_segments(),
            "model": "fake", "elapsed_s": 0.1}
        try:
            plan = asr.plan_align(p, "说话人1：你好世界。\n这是口播测试。",
                                  media_id="m1", backend="builtin")
        finally:
            asr.transcribe_full = orig
        self.assertEqual(plan["backend"], "builtin")
        self.assertEqual(plan["coverage"], 1.0)
        r = asr.apply_segments_to_project(p, plan)
        self.assertEqual(r["added_count"], 2)
        clips = [x for x in p["tracks"]
                 if x["kind"] == "subtitle"][0]["clips"]
        self.assertEqual(clips[0].get("speaker"), 0)
        self.assertEqual(clips[0].get("speaker_label"), "SPEAKER_00")
        self.assertEqual(clips[0].get("asr_backend"), "builtin")

if __name__ == "__main__":
    unittest.main()
