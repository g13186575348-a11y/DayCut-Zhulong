"""DayCut v1.1.1 分工 C 服务层优化测试（C01-C25）。

覆盖 server HTTP（缓存/Range/超时并发/安全头/错误码）、CLI 发现与
JSON/退出码、Ollama 自动探测不覆盖手动、ASR/OpenASR/BaoCut 增量、
smart 下载校验/状态。每项对应回报编号。
"""
import gzip, hashlib, http.client, importlib.util, io, json, os, sys
import tempfile, threading, time, unittest, urllib.error, zipfile
from http.server import ThreadingHTTPServer
from unittest import mock

APP = os.path.join(os.path.dirname(__file__), "..", "..", "app")
sys.path.insert(0, APP)
_TMP = tempfile.mkdtemp(prefix="daycut-v111-")
os.environ.setdefault("DAYCUT_DATA", os.path.join(_TMP, "data"))
os.environ.setdefault("CANVASPR_DATA_DIR", os.path.join(_TMP, "data"))
import ai, asr, engine, server, smart  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "canvaspr_cli",
    os.path.join(os.path.dirname(__file__), "..", "canvaspr.py"))
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      daemon=True)
        cls.thread.start()
        # media file for Range/cache tests
        cls.media_path = os.path.join(_TMP, "clip.mp4")
        with open(cls.media_path, "wb") as f:
            f.write(b"0123456789" * 1000)
        with server.LOCK:
            p = server.proj()
            p["media"] = [{"id": "mtest", "path": cls.media_path,
                           "name": "clip.mp4", "kind": "video",
                           "duration": 1.0, "has_audio": True,
                           "has_video": True}]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=10)
        conn.request(method, path, body=body, headers=headers or {})
        r = conn.getresponse()
        data = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        conn.close()
        return r.status, hdrs, data

    # C01 安全头 + Server 隐藏 + keep-alive
    def test_c01_security_headers(self):
        status, hdrs, _ = self.req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(hdrs["x-content-type-options"], "nosniff")
        self.assertEqual(hdrs["x-frame-options"], "SAMEORIGIN")
        self.assertEqual(hdrs["referrer-policy"], "no-referrer")
        self.assertEqual(hdrs["server"], "DayCut")
        self.assertNotIn("python", hdrs["server"].lower())

    # C02 ETag/304 缓存（index + media）
    def test_c02_etag_304(self):
        status, hdrs, body = self.req("GET", "/")
        self.assertEqual(status, 200)
        etag = hdrs["etag"]
        self.assertIn("no-cache", hdrs["cache-control"])
        status, _, body2 = self.req("GET", "/",
                                    headers={"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(body2, b"")
        status, hdrs, _ = self.req("GET", "/media/mtest")
        self.assertEqual(status, 200)
        status, _, body2 = self.req(
            "GET", "/media/mtest",
            headers={"If-None-Match": hdrs["etag"]})
        self.assertEqual((status, body2), (304, b""))

    # C03 Range/If-Range/416/HEAD/流式
    def test_c03_range(self):
        status, hdrs, body = self.req(
            "GET", "/media/mtest", headers={"Range": "bytes=10-19"})
        self.assertEqual((status, body), (206, b"0123456789"))
        self.assertEqual(hdrs["content-range"], "bytes 10-19/10000")
        status, _, body = self.req(
            "GET", "/media/mtest", headers={"Range": "bytes=-5"})
        self.assertEqual((status, body), (206, b"56789"))
        status, hdrs, _ = self.req(
            "GET", "/media/mtest", headers={"Range": "bytes=-0"})
        self.assertEqual(status, 416)
        self.assertEqual(hdrs["content-range"], "bytes */10000")
        status, _, _ = self.req(
            "GET", "/media/mtest", headers={"Range": "bytes=99999-"})
        self.assertEqual(status, 416)
        # If-Range stale -> full 200, not a spliced partial
        status, _, body = self.req(
            "GET", "/media/mtest",
            headers={"Range": "bytes=0-9", "If-Range": '"stale"'})
        self.assertEqual((status, len(body)), (200, 10000))
        # HEAD: headers only
        status, hdrs, body = self.req("HEAD", "/media/mtest")
        self.assertEqual((status, body), (200, b""))
        self.assertEqual(hdrs["content-length"], "10000")

    # C04 gzip
    def test_c04_gzip(self):
        status, hdrs, body = self.req(
            "GET", "/", headers={"Accept-Encoding": "gzip"})
        self.assertEqual(hdrs.get("content-encoding"), "gzip")
        self.assertIn(b"<html", gzip.decompress(body).lower()[:200]
                      + gzip.decompress(body).lower())
        self.assertLess(len(body), 251017)

    # C05 请求护栏/错误码/查询串路由
    def test_c05_guards_and_codes(self):
        status, _, body = self.req("GET", "/api/project?ts=1")
        self.assertEqual(status, 200)  # query no longer 404s
        status, hdrs, body = self.req("PUT", "/api/project")
        self.assertEqual(status, 405)
        self.assertIn("GET", hdrs["allow"])
        self.assertEqual(json.loads(body)["code"], "method_not_allowed")
        status, _, body = self.req("GET", "/api/nope")
        self.assertEqual((status, json.loads(body)["code"]),
                         (404, "not_found"))
        status, _, body = self.req(
            "POST", "/api/autosave", body=b"[1,2]",
            headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)  # non-object JSON
        status, _, body = self.req(
            "POST", "/api/autosave", body=b"{}",
            headers={"Content-Type": "application/xml"})
        self.assertEqual(status, 415)
        # oversized JSON declared length -> 413 without reading body
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=10)
        conn.putrequest("POST", "/api/autosave")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length",
                       str(server.MAX_JSON_BYTES + 1))
        conn.endheaders()
        r = conn.getresponse(); r.read(); conn.close()
        self.assertEqual(r.status, 413)
        # chunked -> 411
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=10)
        conn.putrequest("POST", "/api/autosave")
        conn.putheader("Transfer-Encoding", "chunked")
        conn.endheaders()
        r = conn.getresponse(); r.read(); conn.close()
        self.assertEqual(r.status, 411)

    # C06 并发上限 503 + job 快照隔离
    def test_c06_concurrency_and_snapshot(self):
        snap = server._job_snapshot(server.STATE["export"])
        snap["pct"] = 999
        self.assertNotEqual(server.STATE["export"]["pct"], 999)
        acquired = [server._CONN_SEM.acquire(blocking=False)
                    for _ in range(64)]
        try:
            status, hdrs, body = self.req("GET", "/api/health")
            self.assertEqual(status, 503)
            self.assertEqual(json.loads(body)["code"], "busy")
        finally:
            for ok in acquired:
                if ok:
                    server._CONN_SEM.release()
        status, _, _ = self.req("GET", "/api/health")
        self.assertEqual(status, 200)

    # C07 health/info 版本
    def test_c07_health_info_version(self):
        status, _, body = self.req("GET", "/api/health")
        d = json.loads(body)
        self.assertEqual(d["version"], "3.2.1")
        self.assertIn("uptime_s", d)
        status, _, body = self.req("GET", "/api/info")
        self.assertEqual(json.loads(body)["version"], "3.2.1")
        self.assertEqual(server.VERSION, "3.2.1")


class CliCase(unittest.TestCase):
    def run_cli(self, *argv):
        import subprocess
        return subprocess.run(
            [sys.executable,
             os.path.join(os.path.dirname(__file__), "..", "canvaspr.py"),
             *argv], capture_output=True, text=True, timeout=60)

    # C08 --version
    def test_c08_version(self):
        r = self.run_cli("--version")
        self.assertEqual((r.returncode, "3.2.1" in r.stdout), (0, True))
        r = self.run_cli("--json", "--version")
        self.assertEqual(json.loads(r.stdout)["version"], "3.2.1")

    # C09 commands 发现
    def test_c09_commands_discovery(self):
        cmds = cli.list_commands()
        names = {c["command"] for c in cmds}
        for want in ("info", "asr transcribe", "smart tts",
                     "subtitle edit", "commands"):
            self.assertIn(want, names)
        self.assertGreater(len(cmds), 60)
        r = self.run_cli("--json", "commands")
        d = json.loads(r.stdout)
        self.assertEqual(d["count"], len(d["commands"]))

    # C10 退出码分级
    def test_c10_exit_codes(self):
        self.assertEqual(cli.classify_error(
            FileNotFoundError("x"))[0], 4)
        conflict = type("ConflictError", (ValueError,), {})("冲突")
        self.assertEqual(cli.classify_error(conflict), (3, "conflict"))
        self.assertEqual(cli.classify_error(
            urllib.error.URLError("down"))[0], 5)
        r = self.run_cli("--json", "no-such-cmd")
        self.assertEqual(r.returncode, 2)
        self.assertEqual(json.loads(r.stdout)["code"], "usage")
        r = self.run_cli("--project", "/tmp/nope-v111.json",
                         "project", "info", "--json")
        self.assertEqual(r.returncode, 4)
        self.assertEqual(json.loads(r.stdout)["code"], "io_error")

    # C11 --json 位置宽容
    def test_c11_trailing_json(self):
        argv, jm = cli._preprocess_argv(["project", "info", "--json"])
        self.assertEqual((argv, jm), (["project", "info"], True))
        argv, jm = cli._preprocess_argv(["--json=true", "info"])
        self.assertEqual((argv, jm), (["info"], True))
        argv, jm = cli._preprocess_argv(
            ["ai", "generate", "--topic", "--json", "--kind", "title"])
        self.assertIn("--json", argv)  # option value untouched
        self.assertFalse(jm)
        r = self.run_cli("commands", "--json")
        self.assertTrue(json.loads(r.stdout)["ok"])

    # C12 session 原子写/损坏恢复
    def test_c12_session_atomic(self):
        with tempfile.TemporaryDirectory() as td:
            old = cli.SESSION_FILE
            cli.SESSION_FILE = os.path.join(td, ".session.json")
            try:
                cli.write_session(os.path.join(td, "p.json"))
                with open(cli.SESSION_FILE, encoding="utf-8") as f:
                    self.assertTrue(json.load(f)["project"]
                                    .endswith("p.json"))
                self.assertFalse(os.path.exists(cli.SESSION_FILE + ".tmp"))
                with open(cli.SESSION_FILE, "w") as f:
                    f.write("{broken")
                args = type("A", (), {"project": None})()
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("CANVASPR_PROJECT", None)
                    with self.assertRaises(ValueError) as cm:
                        cli.resolve_project(args)
                self.assertIn("会话文件损坏", str(cm.exception))
            finally:
                cli.SESSION_FILE = old


class AiCase(unittest.TestCase):
    def setUp(self):
        ai._invalidate_probe_cache()
        self.tmp = tempfile.mkdtemp(prefix="daycut-ai-v111-")
        self._env = os.environ.get("CANVASPR_AI_CONFIG")
        os.environ["CANVASPR_AI_CONFIG"] = os.path.join(
            self.tmp, "ai_config.json")

    def tearDown(self):
        ai._invalidate_probe_cache()
        if self._env is None:
            os.environ.pop("CANVASPR_AI_CONFIG", None)
        else:
            os.environ["CANVASPR_AI_CONFIG"] = self._env

    # C13 probe 缓存 + 手动不覆盖
    def test_c13_probe_cache_manual(self):
        calls = []

        def fake_http(url, payload=None, timeout=5, headers=None):
            calls.append(url)
            return {"models": [{"name": "qwen2.5:7b"},
                               {"name": "llama3:8b"}]}
        cfg = json.loads(json.dumps(ai.DEFAULT_CONFIG))
        cfg.update(model="llama3:8b", model_manual=True)
        with mock.patch.object(ai, "_http_json", fake_http):
            st1 = ai.probe(cfg)
            st2 = ai.probe(cfg)
        self.assertEqual(len(calls), 1)  # second served from cache
        self.assertEqual(st1["model"], "llama3:8b")  # manual kept
        self.assertIn("手动", st1["message"])
        st2["model"] = "poisoned"
        with mock.patch.object(ai, "_http_json", fake_http):
            self.assertEqual(ai.probe(cfg)["model"], "llama3:8b")

    # C14 pick_model 排除非对话/尺寸评分
    def test_c14_pick_model(self):
        self.assertEqual(ai.pick_model(
            ["nomic-embed-text", "qwen2.5:7b"]), "qwen2.5:7b")
        self.assertEqual(ai.pick_model(
            ["qwen2.5:72b", "qwen2.5:14b"]), "qwen2.5:14b")
        self.assertEqual(ai.pick_model(
            ["qwen2.5-coder:7b", "llama3:8b"]), "llama3:8b")
        self.assertEqual(ai.pick_model([None, 3, ""]), "")

    # C15 端点安全 + 设置清空/重置
    def test_c15_endpoint_and_settings(self):
        with self.assertRaises(ai.AIError):
            ai.validate_endpoint("http://user:pass@127.0.0.1:11434")
        cfg = ai.update_settings(
            {"endpoint": "http://127.0.0.1:9999",
             "cloud": {"api_key": "sk-test", "model": "m"}})
        self.assertEqual(cfg["cloud"]["api_key"], "sk-test")
        cfg = ai.update_settings(
            {"endpoint": "", "cloud": {"api_key": ""}})
        self.assertEqual(cfg["endpoint"], ai.DEFAULT_ENDPOINT)
        self.assertEqual(cfg["cloud"]["api_key"], "")
        with self.assertRaises(ai.AIError):
            ai.update_settings({"cloud": {"api_key": "a b"}})

    # C16 chat 瞬时重试 + pull 进度/并发
    def test_c16_chat_retry_pull_progress(self):
        cfg = json.loads(json.dumps(ai.DEFAULT_CONFIG))
        attempts = []

        def flaky(url, payload=None, timeout=5, headers=None):
            attempts.append(url)
            if len(attempts) == 1:
                raise urllib.error.URLError("reset")
            return {"message": {"content": "你好"}}
        with mock.patch.object(ai, "probe",
                               return_value={"state": "on",
                                             "model": "qwen2.5:7b",
                                             "message": ""}), \
                mock.patch.object(ai, "_http_json", flaky), \
                mock.patch.object(ai.time, "sleep", lambda *_: None):
            r = ai.chat([{"role": "user", "content": "hi"}], cfg=cfg)
        self.assertEqual((r["text"], len(attempts)), ("你好", 2))

        class FakeResp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): self.close()
        lines = (json.dumps({"status": "pulling",
                             "completed": 50, "total": 100}) + "\n"
                 + json.dumps({"status": "success"}) + "\n").encode()
        seen = []
        with mock.patch.object(
                ai.urllib.request, "urlopen",
                return_value=FakeResp(lines)), \
                mock.patch.object(ai, "probe", return_value={}):
            st = ai._do_pull("qwen2.5:7b", cfg,
                             progress_cb=seen.append)
        self.assertTrue(st["done"])
        self.assertTrue(any(x.get("pct") == 50.0 for x in seen))
        ai._pull.update(running=True, model="busy")
        try:
            with self.assertRaises(ai.AIError):
                ai.pull_sync("qwen2.5:7b")
        finally:
            ai._pull.update(running=False)


class FakeResp:
    def __init__(self, body, status=200, headers=None):
        self._body = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, n=-1):
        return self._body.read(n)

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class AsrSmartCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="daycut-asr-v111-")
        self._saved = {k: os.environ.get(k) for k in (
            "CANVASPR_DATA_DIR", "CANVASPR_ASR_DOWNLOAD_BASE",
            "CANVASPR_SMART_HF_BASE", "CANVASPR_CUTOUT_MODEL",
            "CANVASPR_SEPARATE_MODEL", "CANVASPR_PIPER_BIN",
            "CANVASPR_TTS_VOICE")}
        os.environ["CANVASPR_DATA_DIR"] = self.tmp
        for k in list(self._saved)[1:]:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # C17 下载校验：超量中止 / Content-Range 错位重下 / 镜像 scheme
    def test_c17_download_hardening(self):
        payload = b"x" * 100
        sha = hashlib.sha256(payload).hexdigest()
        for mod, err in ((asr, asr.ASRError), (smart, smart.SmartError)):
            dest = os.path.join(self.tmp, mod.__name__, "f.bin")
            with mock.patch.object(
                    mod.urllib.request, "urlopen",
                    return_value=FakeResp(b"y" * 500)):
                with self.assertRaises(err):
                    mod._download_file("https://example.invalid/f",
                                       dest, 100, sha, label="测试")
            # resume with wrong Content-Range -> restart from 0, succeed
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest + ".part", "wb") as f:
                f.write(b"z" * 40)
            responses = [FakeResp(payload[40:], 206,
                                  {"Content-Range": "bytes 0-99/100"}),
                         FakeResp(payload, 200)]
            with mock.patch.object(mod.urllib.request, "urlopen",
                                   side_effect=responses):
                r = mod._download_file("https://example.invalid/f",
                                       dest, 100, sha, label="测试")
            self.assertFalse(r["cached"])
            with open(dest, "rb") as f:
                self.assertEqual(f.read(), payload)
        os.environ["CANVASPR_ASR_DOWNLOAD_BASE"] = "file:///etc"
        with self.assertRaises(asr.ASRError):
            asr._download_url("ggml.bin")
        os.environ["CANVASPR_SMART_HF_BASE"] = "file:///etc"
        with self.assertRaises(smart.SmartError):
            smart._hf_url("https://huggingface.co/x/y")

    # C18 binary 版本身份缓存 + catalog 断点状态
    def test_c18_version_identity_catalog(self):
        script = os.path.join(self.tmp, "whisper-cli")
        with open(script, "w") as f:
            f.write("#!/bin/sh\necho 'whisper.cpp version: 1.0'\n")
        os.chmod(script, 0o755)
        asr._version_cache.clear()
        self.assertEqual(asr.binary_version(script), "1.0")
        with open(script, "w") as f:  # same path, new binary
            f.write("#!/bin/sh\necho 'whisper.cpp version: 2.0-longer'\n")
        os.chmod(script, 0o755)
        self.assertEqual(asr.binary_version(script), "2.0-longer")
        os.makedirs(asr.model_dir(), exist_ok=True)
        meta = asr.MODEL_CATALOG[asr.DEFAULT_MODEL]
        with open(os.path.join(asr.model_dir(),
                               meta["file"] + ".part"), "wb") as f:
            f.write(b"x" * 1000)
        entry = next(e for e in asr._catalog_status()
                     if e["name"] == asr.DEFAULT_MODEL)
        self.assertTrue(entry["resumable"])
        self.assertEqual(entry["partial_bytes"], 1000)

    # C19 对轴 bisect：正确 + 长稿不二次方爆炸
    def test_c19_align_bisect(self):
        segs = [{"start": i * 2.0, "end": i * 2.0 + 1.8,
                 "text": "这是第%d句口播内容啊" % i, "tokens": []}
                for i in range(300)]
        script = "\n".join(s["text"] for s in segs)
        t0 = time.time()
        r = asr.align_manuscript(script, segs)
        elapsed = time.time() - t0
        self.assertEqual(len(r["segments"]), 300)
        self.assertGreater(r["coverage"], 0.9)
        self.assertLess(elapsed, 5.0)

    # C20 SRT BOM/CRLF/钳制 + 字幕说话人字段 + NaN 段丢弃
    def test_c20_srt_and_segments(self):
        text = ("\ufeff1\r\n00:00:01,000 --> 00:00:02,000\r\n"
                "[SPEAKER_01] 你好\r\n\r\n"
                "2\r\n00:00:03,000 --> 00:00:04,000\r\n世界\r\n")
        segs = asr.parse_srt_text(text)
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0]["speaker"], 1)
        out = asr.segments_to_srt(
            [{"start": -5, "end": -4, "text": "x", "speaker": 0}])
        self.assertIn("00:00:00,000 --> 00:00:00,100", out)
        norm = asr.normalize_segments([
            {"start": float("nan"), "end": 1, "text": "坏"},
            {"start": 0, "end": 1, "text": "好"}])
        self.assertEqual([s["text"] for s in norm], ["好"])
        p = engine.new_project()
        clip = engine.add_subtitle(p, "一句", start=0, duration=1)
        clip["speaker"] = 1
        clip["speaker_label"] = "SPEAKER_01"
        listed = asr.subtitle_segments(p)
        self.assertEqual(listed[0]["speaker_label"], "SPEAKER_01")

    # C21 smart zip 解压护栏
    def test_c21_zip_guards(self):
        dest = os.path.join(self.tmp, "unz")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            info = zipfile.ZipInfo("link")
            info.external_attr = 0o120777 << 16
            zf.writestr(info, "/etc/passwd")
        buf.seek(0)
        with zipfile.ZipFile(buf) as zf:
            with self.assertRaises(smart.SmartError):
                smart._safe_extract_zip(zf, dest)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("../evil.txt", "x")
        buf.seek(0)
        with zipfile.ZipFile(buf) as zf:
            with self.assertRaises(smart.SmartError):
                smart._safe_extract_zip(zf, dest)

    # C22 smart 状态：截断模型不报 ready + catalog 断点
    def test_c22_smart_detect_corrupt(self):
        os.makedirs(smart.model_dir(), exist_ok=True)
        meta = smart.CUTOUT_MODELS[smart.DEFAULT_CUTOUT_MODEL]
        with open(os.path.join(smart.model_dir(), meta["file"]),
                  "wb") as f:
            f.write(b"truncated")
        st = smart.detect(probe_runtime=False)
        cut = st["capabilities"]["cutout"]
        self.assertEqual(cut["state"], "model_corrupt")
        self.assertFalse(cut["ok"])
        entry = cut["catalog"][smart.DEFAULT_CUTOUT_MODEL]
        self.assertTrue(entry["size_mismatch"])

    # C23 ORT session 身份缓存/有界
    def test_c23_ort_session_identity(self):
        created = []

        class FakeSession:
            def __init__(self, path, sess_options=None, providers=None):
                created.append(path)

        class FakeOrt:
            class SessionOptions:
                pass
            InferenceSession = FakeSession
        smart._ort_session._cache = {}
        with mock.patch.object(smart, "_require_runtime",
                               return_value=(object(), FakeOrt)):
            paths = []
            for i in range(3):
                mp = os.path.join(self.tmp, f"m{i}.onnx")
                with open(mp, "wb") as f:
                    f.write(b"x" * (10 + i))
                paths.append(mp)
                smart._ort_session(mp)
            self.assertEqual(len(created), 3)
            self.assertLessEqual(len(smart._ort_session._cache), 2)
            smart._ort_session(paths[2])  # cached, no new session
            self.assertEqual(len(created), 3)
            with open(paths[2], "wb") as f:  # model replaced same path
                f.write(b"y" * 999)
            smart._ort_session(paths[2])
            self.assertEqual(len(created), 4)
        smart._ort_session._cache = {}

    # C24 TTS 原子输出：失败不毁旧文件
    def test_c24_tts_atomic(self):
        out = os.path.join(self.tmp, "voice.wav")
        with open(out, "wb") as f:
            f.write(b"previous-good")
        fail = mock.Mock(returncode=1, stderr="boom", stdout="")
        with mock.patch.object(smart, "_require_capability",
                               return_value=({}, {})), \
                mock.patch.object(smart, "_find_piper",
                                  return_value=("/bin/piper", "env", None)), \
                mock.patch.object(smart, "_find_tts_voice",
                                  return_value=("/tmp/v.onnx", "env", None)), \
                mock.patch.object(smart.subprocess, "run",
                                  return_value=fail):
            with self.assertRaises(smart.SmartError):
                smart.tts("你好", out)
        with open(out, "rb") as f:
            self.assertEqual(f.read(), b"previous-good")

    # C25 磁盘空间预检（下载前失败，不联网）
    def test_c25_disk_preflight(self):
        low = mock.Mock(free=1024)
        for mod, err in ((asr, asr.ASRError), (smart, smart.SmartError)):
            with mock.patch.object(mod.shutil, "disk_usage",
                                   return_value=low):
                with self.assertRaises(err) as cm:
                    mod._check_disk_space(self.tmp, 200 * 1048576, "模型")
            self.assertIn("磁盘空间不足", str(cm.exception))
        self.assertEqual((asr.VERSION, smart.VERSION, ai.VERSION,
                          cli.VERSION), ("3.2.1",) * 4)


if __name__ == "__main__":
    unittest.main()
