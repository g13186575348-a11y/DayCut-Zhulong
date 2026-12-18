"""DayCut 智能媒体单元测试（v0.6：抠像/人声分离/TTS 配音）。

覆盖：无运行时/无模型/无程序时 detect 三能力状态与中文引导、
环境变量手动配置不被覆盖、目录表完整性（大小/sha256）、下载断点
续传与 sha256 校验、纯函数（推理尺寸/双线性缩放/PNG 写出/STFT
往返/分块起点/文案校验/wav 回读/输出格式校验）、参数护栏中文报错。
真推理冒烟单独脚本跑（需模型，不进单测）；numpy 缺失时相关用例跳过。
"""
import hashlib, http.server, json, os, struct, sys, tempfile, threading
import unittest, wave, zlib
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "app"))
import smart

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None

ENV_KEYS = ("CANVASPR_DATA_DIR", "CANVASPR_SMART_RUNTIME",
            "CANVASPR_CUTOUT_MODEL", "CANVASPR_SEPARATE_MODEL",
            "CANVASPR_PIPER_BIN", "CANVASPR_TTS_VOICE",
            "CANVASPR_SMART_HF_BASE")


class EnvGuard(unittest.TestCase):
    """隔离智能媒体相关环境变量与数据目录，互不污染。"""

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in ENV_KEYS}
        self.tmp = tempfile.mkdtemp(prefix="daycut-smart-test-")
        os.environ["CANVASPR_DATA_DIR"] = self.tmp
        for k in ENV_KEYS[1:]:
            os.environ.pop(k, None)
        smart._piper_version_cache.clear()
        # 运行时导入缓存可能已被真冒烟污染：单测只测探测逻辑时
        # 不清 _NP/_ORT（清了也无法卸载已导入模块），detect 的
        # no_runtime 断言改走 env_invalid/模型缺失等确定路径。

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        smart._piper_version_cache.clear()


class Catalog(unittest.TestCase):
    def test_catalog_integrity(self):
        for key, wheels in smart.RUNTIME_CATALOG.items():
            self.assertEqual(len(wheels), 2, key)
            for w in wheels:
                self.assertGreater(w["bytes"], 1_000_000)
                self.assertRegex(w["sha256"], r"^[0-9a-f]{64}$")
                self.assertIn("cp312", w["file"])
                self.assertTrue(w["url"].startswith("https://"))
        for name, meta in smart.CUTOUT_MODELS.items():
            self.assertGreater(meta["bytes"], 1_000_000, name)
            self.assertRegex(meta["sha256"], r"^[0-9a-f]{64}$")
        self.assertIn(smart.DEFAULT_CUTOUT_MODEL, smart.CUTOUT_MODELS)
        self.assertEqual(smart.SEPARATE_MODEL["dim_f"], 3072)
        self.assertEqual(smart.SEPARATE_MODEL["dim_t"], 256)
        self.assertEqual(smart.MDX_CHUNK, 261120)
        for key, meta in smart.PIPER_BINARY_CATALOG.items():
            self.assertRegex(meta["sha256"], r"^[0-9a-f]{64}$", key)
        voice = smart.TTS_VOICES[smart.DEFAULT_TTS_VOICE]
        self.assertEqual(voice["sample_rate"], 22050)
        self.assertRegex(voice["config_sha256"], r"^[0-9a-f]{64}$")

    def test_hf_mirror_override(self):
        os.environ["CANVASPR_SMART_HF_BASE"] = "https://hf-mirror.com"
        try:
            self.assertEqual(
                smart._hf_url("https://huggingface.co/Xenova/modnet/x"),
                "https://hf-mirror.com/Xenova/modnet/x")
            self.assertEqual(
                smart._hf_url("https://github.com/a/b"),
                "https://github.com/a/b")
        finally:
            os.environ.pop("CANVASPR_SMART_HF_BASE", None)


class Detect(EnvGuard):
    def test_empty_data_dir_guides(self):
        st = smart.detect(probe_runtime=False)
        self.assertFalse(st["ok"])
        caps = st["capabilities"]
        self.assertEqual(set(caps), {"cutout", "separate", "tts"})
        # 无 piper/语音：tts 必为 no_binary 或 no_model 且带引导
        self.assertIn(caps["tts"]["state"], ("no_binary", "no_model"))
        self.assertIn("一键下载", caps["tts"]["action_text"])
        self.assertIn("MODNet", st["guide"]["cutout_text"])
        self.assertIn("MDX-Net", st["guide"]["separate_text"])
        self.assertIn("不上传", st["guide"]["privacy_text"])
        self.assertIn("多音字", st["guide"]["tts_reading_text"])
        # 目录表带大小/落点（ensure 结构）
        cat = caps["cutout"]["catalog"]["modnet"]
        self.assertEqual(cat["bytes"], 25888640)
        self.assertFalse(cat["installed"])
        self.assertTrue(cat["dest"].endswith(
            os.path.join("smart", "models", "modnet.onnx")))
        self.assertEqual(caps["separate"]["catalog"]["bytes"], 66762490)
        self.assertGreater(st["runtime_download_bytes"] or 0, 0)

    def test_env_invalid_not_overridden(self):
        os.environ["CANVASPR_CUTOUT_MODEL"] = "/nonexistent/modnet.onnx"
        os.environ["CANVASPR_PIPER_BIN"] = "/nonexistent/piper"
        os.environ["CANVASPR_SMART_RUNTIME"] = "/nonexistent/runtime"
        st = smart.detect(probe_runtime=False)
        self.assertEqual(st["capabilities"]["cutout"]["state"],
                         "env_invalid")
        self.assertIn("手动配置不会被自动探测覆盖",
                      st["capabilities"]["cutout"]["message"])
        self.assertEqual(st["capabilities"]["tts"]["state"],
                         "env_invalid")
        # 运行时 env 非法：_import_runtime 报 env_invalid 不悄悄改用
        rt = smart._import_runtime()
        if smart._NP is None:  # 已导入过运行时则缓存优先
            self.assertEqual(rt["state"], "env_invalid")

    def test_fake_model_and_piper_ready_paths(self):
        # 放假模型文件 + 假 piper（--version 可跑）+ 假语音
        os.makedirs(smart.model_dir(), exist_ok=True)
        for fname in ("modnet.onnx",
                      smart.SEPARATE_MODEL["file"]):
            with open(os.path.join(smart.model_dir(), fname), "wb") as f:
                f.write(b"fake")
        piper_dir = os.path.join(smart.binary_dir(), "piper")
        os.makedirs(piper_dir, exist_ok=True)
        piper = os.path.join(piper_dir, smart._piper_exe_name())
        with open(piper, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho 1.2.0\n")
        os.chmod(piper, 0o755)
        os.makedirs(smart.tts_model_dir(), exist_ok=True)
        for fname in ("zh_CN-huayan-medium.onnx",
                      "zh_CN-huayan-medium.onnx.json"):
            with open(os.path.join(smart.tts_model_dir(), fname), "wb") as f:
                f.write(b"fake")
        st = smart.detect(probe_runtime=False)
        caps = st["capabilities"]
        self.assertEqual(caps["tts"]["state"], "ready")
        self.assertEqual(caps["tts"]["binary_version"], "1.2.0")
        self.assertEqual(caps["cutout"]["model_name"], "modnet")
        self.assertEqual(caps["cutout"]["model_source"], "data")
        self.assertIsNotNone(caps["separate"]["model"])

    def test_tts_voice_config_missing(self):
        piper_dir = os.path.join(smart.binary_dir(), "piper")
        os.makedirs(piper_dir, exist_ok=True)
        piper = os.path.join(piper_dir, smart._piper_exe_name())
        with open(piper, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\necho 1.2.0\n")
        os.chmod(piper, 0o755)
        os.makedirs(smart.tts_model_dir(), exist_ok=True)
        with open(os.path.join(smart.tts_model_dir(),
                               "zh_CN-huayan-medium.onnx"), "wb") as f:
            f.write(b"fake")
        st = smart.detect(probe_runtime=False)
        self.assertEqual(st["capabilities"]["tts"]["state"], "no_model")
        self.assertIn("配置文件", st["capabilities"]["tts"]["message"])

    def test_bundled_piper_subdir_found_without_env(self):
        # 回归：随包布局 bin/piper/piper.exe，CLI 直跑不经 server
        # 的 CANVASPR_PIPER_BIN 桥接也须探测到（2026-12-15 修复）。
        root = os.path.join(self.tmp, "bundle")
        app_dir = os.path.join(root, "app")
        piper_dir = os.path.join(root, "bin", "piper")
        os.makedirs(app_dir)
        os.makedirs(piper_dir)
        piper = os.path.join(piper_dir, smart._piper_exe_name())
        with open(piper, "wb") as f:
            f.write(b"fake")
        saved = smart._HERE
        smart._HERE = app_dir
        try:
            path, src, err = smart._find_piper()
        finally:
            smart._HERE = saved
        self.assertIsNone(err)
        self.assertEqual(path, piper)
        self.assertEqual(src, "bundled")


class PureFunctions(unittest.TestCase):
    def test_cutout_input_size(self):
        self.assertEqual(smart.cutout_input_size(1024, 683), (512, 352))
        self.assertEqual(smart.cutout_input_size(512, 512), (512, 512))
        self.assertEqual(smart.cutout_input_size(100, 50), (96, 64))
        self.assertEqual(smart.cutout_input_size(1920, 1080, 1024),
                         (1024, 576))
        with self.assertRaises(smart.SmartError):
            smart.cutout_input_size(0, 100)
        with self.assertRaises(smart.SmartError):
            smart.cutout_input_size(100, 100, 32)

    def test_mdx_chunk_starts(self):
        self.assertEqual(smart.mdx_chunk_starts(1000), [0])
        self.assertEqual(smart.mdx_chunk_starts(smart.MDX_CHUNK), [0])
        starts = smart.mdx_chunk_starts(44100 * 20, 0.25)
        self.assertEqual(starts[0], 0)
        self.assertEqual(starts[-1] + smart.MDX_CHUNK, 44100 * 20)
        # 每样本被覆盖：相邻起点间距 <= 块长
        for a, b in zip(starts, starts[1:]):
            self.assertLessEqual(b - a, smart.MDX_CHUNK)
        with self.assertRaises(smart.SmartError):
            smart.mdx_chunk_starts(1000, 0.9)
        with self.assertRaises(smart.SmartError):
            smart.mdx_chunk_starts(0)

    def test_validate_tts_text(self):
        self.assertEqual(smart.validate_tts_text(" 你好。\n"), "你好。")
        with self.assertRaises(smart.SmartError):
            smart.validate_tts_text("   ")
        with self.assertRaises(smart.SmartError):
            smart.validate_tts_text("字" * (smart.MAX_TTS_CHARS + 1))
        with self.assertRaises(smart.SmartError):
            smart.validate_tts_text(None)

    def test_video_out_format(self):
        self.assertEqual(smart._video_out_format("a.webm"), "webm")
        self.assertEqual(smart._video_out_format("a.MOV"), "mov")
        with self.assertRaises(smart.SmartError) as cm:
            smart._video_out_format("a.mp4")
        self.assertIn("MP4 不支持透明", str(cm.exception))

    def test_wav_info(self):
        tmp = tempfile.mkdtemp(prefix="daycut-smart-wav-")
        path = os.path.join(tmp, "t.wav")
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(22050)
            wf.writeframes(b"\x00\x00" * 22050)
        info = smart.wav_info(path)
        self.assertEqual(info["sample_rate"], 22050)
        self.assertEqual(info["duration_s"], 1.0)
        bad = os.path.join(tmp, "bad.wav")
        with open(bad, "wb") as f:
            f.write(b"not a wav")
        with self.assertRaises(smart.SmartError):
            smart.wav_info(bad)

    @unittest.skipIf(np is None, "numpy 未装")
    def test_resize_bilinear(self):
        arr = np.arange(16, dtype=np.float32).reshape(4, 4)
        out = smart.resize_bilinear(np, arr, 2, 2)
        self.assertEqual(out.shape, (2, 2))
        # 双线性 4->2 取 2x2 块中心加权：左上约 (0+1+4+5)/4=2.5
        self.assertAlmostEqual(float(out[0, 0]), 2.5, places=5)
        same = smart.resize_bilinear(np, arr, 4, 4)
        self.assertTrue(np.allclose(same, arr))
        rgb = np.zeros((10, 20, 3), dtype=np.uint8)
        self.assertEqual(
            smart.resize_bilinear(np, rgb, 5, 5).shape, (5, 5, 3))

    @unittest.skipIf(np is None, "numpy 未装")
    def test_write_png_rgba(self):
        tmp = tempfile.mkdtemp(prefix="daycut-smart-png-")
        path = os.path.join(tmp, "x.png")
        rgba = np.zeros((3, 2, 4), dtype=np.uint8)
        rgba[:, :, 3] = 128
        n = smart.write_png_rgba(path, np, rgba)
        self.assertEqual(n, os.path.getsize(path))
        with open(path, "rb") as f:
            data = f.read()
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        # IHDR: 宽2 高3 位深8 色型6(RGBA)
        ihdr = data[16:29]
        w, h, depth, ctype = struct.unpack(">IIBB", ihdr[:10])
        self.assertEqual((w, h, depth, ctype), (2, 3, 8, 6))
        # IDAT 解压后每行 filter 字节 + 2*4 像素字节
        idat_len = struct.unpack(">I", data[33:37])[0]
        raw = zlib.decompress(data[41:41 + idat_len])
        self.assertEqual(len(raw), 3 * (1 + 2 * 4))

    @unittest.skipIf(np is None, "numpy 未装")
    def test_stft_istft_roundtrip(self):
        rng = np.random.default_rng(42)
        x = (rng.standard_normal((2, 44100)) * 0.1).astype(np.float32)
        spec = smart.stft(np, x, 6144, 1024)
        self.assertEqual(spec.shape[0], 2)
        self.assertEqual(spec.shape[1], 3073)
        y = smart.istft(np, spec, 6144, 1024, x.shape[1])
        self.assertLess(float(np.abs(x - y).max()), 1e-4)
        # MDX 块长恰好给出 dim_t=256 帧
        chunk = np.zeros((2, smart.MDX_CHUNK), dtype=np.float32)
        spec2 = smart.stft(np, chunk, 6144, 1024)
        self.assertEqual(spec2.shape, (2, 3073, 256))


class ParamGuards(EnvGuard):
    def test_cutout_guards(self):
        with self.assertRaises(smart.SmartError):
            smart.cutout_image("/nonexistent/x.jpg")
        with self.assertRaises(smart.SmartError) as cm:
            smart.cutout_image(__file__, "/tmp/x.jpg")
        self.assertIn(".png", str(cm.exception))
        with self.assertRaises(smart.SmartError):
            smart.cutout_video("/nonexistent/x.mp4", "/tmp/x.mp4")
        with self.assertRaises(smart.SmartError):
            smart.cutout_image(__file__, "/tmp/x.png", model="nope")

    def test_separate_guards(self):
        with self.assertRaises(smart.SmartError):
            smart.separate_vocals("/nonexistent/x.wav")
        with self.assertRaises(smart.SmartError):
            smart.separate_vocals(__file__, overlap=2.0)
        with self.assertRaises(smart.SmartError):
            smart.separate_vocals(__file__, max_seconds=0)

    def test_tts_guards(self):
        with self.assertRaises(smart.SmartError):
            smart.tts("", "/tmp/x.wav")
        with self.assertRaises(smart.SmartError):
            smart.tts("你好", "/tmp/x.mp3")
        with self.assertRaises(smart.SmartError):
            smart.tts("你好", "/tmp/x.wav", speed=3.0)
        with self.assertRaises(smart.SmartError):
            smart.tts("你好", "/tmp/x.wav", voice="nope")

    def test_download_unknown(self):
        with self.assertRaises(smart.SmartError):
            smart.download("nope")
        with self.assertRaises(smart.SmartError):
            smart.download_cutout_model("nope")
        with self.assertRaises(smart.SmartError):
            smart.download_tts_voice("nope")


class DownloadResume(EnvGuard):
    """本地 HTTP 服务器验 Range 续传 + sha256 校验（同 asr 单测模式）。"""

    def _serve(self, payload, ranges):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                rng = self.headers.get("Range")
                ranges.append(rng)
                if rng:
                    start = int(rng.split("=")[1].split("-")[0])
                    body = payload[start:]
                    self.send_response(206)
                    self.send_header("Content-Range",
                                     f"bytes {start}-{len(payload)-1}/"
                                     f"{len(payload)}")
                else:
                    body = payload
                    self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv

    def test_resume_and_checksum(self):
        payload = b"daycut-smart-" * 1000
        sha = hashlib.sha256(payload).hexdigest()
        ranges = []
        srv = self._serve(payload, ranges)
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/model.onnx"
            dest = os.path.join(self.tmp, "model.onnx")
            # 预置一半 .part，下载应带 Range 续传
            with open(dest + ".part", "wb") as f:
                f.write(payload[:5000])
            r = smart._download_file(url, dest, len(payload), sha,
                                     label="测试模型")
            self.assertFalse(r["cached"])
            self.assertEqual(ranges[0], "bytes=5000-")
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), payload)
            # 再下走缓存、不发请求
            r2 = smart._download_file(url, dest, len(payload), sha,
                                      label="测试模型")
            self.assertTrue(r2["cached"])
            self.assertEqual(len(ranges), 1)
            # sha 不符：删坏文件并中文报错
            dest2 = os.path.join(self.tmp, "bad.onnx")
            with self.assertRaises(smart.SmartError) as cm:
                smart._download_file(url, dest2, len(payload),
                                     "0" * 64, label="测试模型")
            self.assertIn("校验失败", str(cm.exception))
            self.assertFalse(os.path.exists(dest2 + ".part"))
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
