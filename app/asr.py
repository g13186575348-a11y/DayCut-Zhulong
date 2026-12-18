"""DayCut·烛龙 本地 ASR 字幕（v3.2.1）。

本地语音识别生成字幕 + Descript 式改文字稿剪视频：
- 引擎选 whisper.cpp 官方预编译 whisper-cli（单 exe + ggml 动态库，
  MIT 许可），模型 ggml 量化文件按需一键下载到数据目录，不塞安装包、
  不上传任何音频；标准库 + 外部二进制，零重依赖进主程序。
- 自动接入模式与 ai.py（Ollama）一致：启动/调用时自动探测
  （环境变量 > 随包 bin/ > 数据目录 > PATH），手动环境变量配置
  不被自动探测覆盖（设了但路径不存在时中文报错、不悄悄改用别的），
  未就绪给中文引导结构（ensure_model 只给指引、不静默大下载；
  download_model / download_binary 才是显式下载，带断点续传、
  大小与 sha256 校验、进度回调）。
- transcribe()：ffmpeg 抽 16k 单声道 wav 临时文件 -> whisper-cli
  -ojf 全量 JSON -> 分段 + 词（token）级时间戳；超时看门狗、
  临时文件清理、错误全中文。
- transcribe_to_project()：识别结果按 engine 字幕结构落 S1 字幕轨
  （只 import engine 组合其公开函数，不改 engine）；断句合并策略
  见 normalize_segments（过短合并、过长按标点/token 时间拆分、
  标点保留）。
- cut_by_transcript()：删掉某几句字幕 = 剪掉对应口播时间区间并
  全轨波纹拼接（split_clip/remove_clip 组合，一次撤销步）。

选型实测（2026-12-14 本 VM，官方 b5907 预编译 + 中文公开样本
20.84s 拼接，详见交付回报）：small-q5_1（190MB）简体、近乎全对，
base-q5_1（60MB）更快但输出繁体倾向，故默认 small-q5_1。
注意：给 whisper 加 --prompt 强制简体会截断长音频（实测 20.8s
样本在 15.2s 处断尾），本模块不用 prompt。

OpenASR 借鉴（2026-12-15，用户令「抄过来」）：QuintinShaw/openasr
开源核心 Apache-2.0（模型包各自上游许可、品牌保留，见
THIRD_PARTY_NOTICES.md）。抄的是两件能力与接口形状，不并入其
Rust 代码、不随包分发其模型：①带说话人标记的 SRT
（transcribe --diarize）；②现成口播稿对齐音频生成时间轴
（align --transcript）。落地分两路：本机装有 openasr CLI 时作
可选本地后端真跑（自动探测、不静默下载模型、stdin 关闭使首跑
下载确认 fail-closed）；没装时稿子对轴走自研重写——whisper
token 级时间戳 + 稿子/ASR 文本单调序列对齐（align_manuscript），
说话人分离无模型不假装，明确中文引导装 OpenASR。
"""
import hashlib, json, math, os, re, shutil, subprocess, sys, tempfile
import threading, time, urllib.error, urllib.request, zipfile

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import engine  # noqa: E402  (same-dir sibling; CLI/server put app/ on path)

VERSION = "3.2.1"
WHISPER_CPP_BUILD = "b5907"          # 官方预编译构建（2026-11-20）
WHISPER_CPP_VERSION = "1.9.6"
DEFAULT_MODEL = "small-q5_1"
DEFAULT_LANGUAGE = "zh"

# 模型目录：大小/sha256 为 Hugging Face ggerganov/whisper.cpp 仓库
# LFS 指针实测值（2026-12-14 核对，下载后逐字节校验）。
MODEL_CATALOG = {
    "small-q5_1": {
        "file": "ggml-small-q5_1.bin", "bytes": 190085487,
        "sha256": "ae85e4a935d7a567bd102fe55afc16bb595bdb618e11b2fc7591bc08120411bb",
        "label": "small 量化版（推荐：简体中文准，约 181MB）",
    },
    "base-q5_1": {
        "file": "ggml-base-q5_1.bin", "bytes": 59707625,
        "sha256": "422f1ae452ade6f30a004d7e5c6a43195e4433bc370bf23fac9cc591f01a8898",
        "label": "base 量化版（轻量快，约 57MB；中文可能出繁体）",
    },
    "tiny-q5_1": {
        "file": "ggml-tiny-q5_1.bin", "bytes": 32152673,
        "sha256": "818710568da3ca15689e31a743197b520007872ff9576237bda97bd1b469c3d7",
        "label": "tiny 量化版（最轻，约 31MB；准确率明显低，只作兜底）",
    },
    "small": {
        "file": "ggml-small.bin", "bytes": 487601967,
        "sha256": "1be3a9b2063867b937e64e2ec7483364a79917e157fa98c5d94b5c1fffea987b",
        "label": "small 完整版（约 465MB，质量上限略高，下载慢）",
    },
}
_MODEL_PREFERENCE = ("small-q5_1", "small", "base-q5_1", "tiny-q5_1")
DEFAULT_DOWNLOAD_BASE = ("https://huggingface.co/ggerganov/whisper.cpp"
                         "/resolve/main")

# 官方预编译二进制（GitHub ggml-org/whisper.cpp release b5907，
# sha256 为 GitHub 资产 digest，2026-12-14 实测下载核对一致）。
BINARY_CATALOG = {
    "win-x64": {
        "file": "whisper-bin-x64.zip", "bytes": 9168428,
        "sha256": "ecca07b277d943e9b9f4712856a144b857271a6b333104e511e1988e80db582b",
        "url": ("https://github.com/ggml-org/whisper.cpp/releases/download/"
                "b5907/whisper-bin-x64.zip"),
        "exe": "whisper-cli.exe",
    },
    "linux-x64": {
        "file": "whisper-bin-ubuntu-x64.tar.gz", "bytes": 10413708,
        "sha256": "a6199027fe5b4239c84171d2bca4c0ff44ec86a515494d5a39b237b212d429bd",
        "url": ("https://github.com/ggml-org/whisper.cpp/releases/download/"
                "b5907/whisper-bin-ubuntu-x64.tar.gz"),
        "exe": "whisper-cli",
    },
}
# Windows 包里 whisper-cli 真正需要的子集（PE 导入表实测：
# whisper-cli.exe -> whisper.dll/ggml.dll -> ggml-base.dll；
# ggml-cpu-*.dll 由 ggml 按 CPU 指令集运行时挑选，整组保留；
# 另需 VC++ 运行库 MSVCP140/VCRUNTIME140/VCOMP140，随包附带或
# 装 VC++ Redistributable，见 guide）。
_WIN_BIN_KEEP = ("whisper-cli.exe", "whisper.dll", "ggml.dll",
                 "ggml-base.dll")
_LINUX_BIN_KEEP = ("whisper-cli", "libwhisper.so", "libwhisper.so.1",
                   "libwhisper.so.1.9.6", "libggml.so", "libggml.so.1",
                   "libggml.so.1.0.0", "libggml-base.so",
                   "libggml-base.so.1", "libggml-base.so.1.0.0")

GUIDE = {
    "binary_text": (
        "未找到本地语音识别程序 whisper-cli。正常打包版会随包放在 "
        "bin 目录下；若缺失，可一键下载官方预编译版（约 9MB）到数据"
        "目录，或手动把 whisper-cli（Windows 为 whisper-cli.exe 及同"
        "目录 ggml*.dll/whisper.dll）放到数据目录 asr/bin 下，也可设"
        "环境变量 CANVASPR_ASR_BIN 指向它。Windows 还需 VC++ 运行库"
        "（MSVCP140/VCRUNTIME140/VCOMP140）：打包版应随包附带，缺失时"
        "装 Microsoft VC++ Redistributable x64。"),
    "model_text": (
        "识别模型还没下载。首次使用点「一键下载模型」：默认 small "
        "量化版约 181MB，下载到数据目录 asr/models，带断点续传与 "
        "sha256 校验；下完自动接入，之后识别完全在本机、不上传。"
        "网络慢可选 base 量化版（约 57MB，中文可能出繁体）。"
        "也可手动把 ggml-*.bin 放进 asr/models，或设环境变量 "
        "CANVASPR_ASR_MODEL 指向模型文件；国内网络下不动时可设 "
        "CANVASPR_ASR_DOWNLOAD_BASE 为镜像地址"
        "（如 https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main）。"),
    "privacy_text": "识别全程在本机 CPU 上跑，音频不上传任何服务器。",
}


class ASRError(ValueError):
    """本地 ASR 错误：中文可读（CLI/GUI 直接展示）。"""


# ---------------- 路径与探测（自动接入，同 ai.py 模式） ----------------

def data_dir():
    env = os.environ.get("CANVASPR_DATA_DIR")
    if env:
        return env
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return os.path.join(base, "DayCut")
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support/DayCut")
    base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser(
        "~/.local/share")
    return os.path.join(base, "DayCut")


def model_dir():
    return os.path.join(data_dir(), "asr", "models")


def binary_dir():
    return os.path.join(data_dir(), "asr", "bin")


def _exe_name():
    return "whisper-cli.exe" if os.name == "nt" else "whisper-cli"


def _binary_candidates():
    roots = [_HERE, os.path.dirname(_HERE),
             os.path.join(_HERE, "bin"),
             os.path.join(os.path.dirname(_HERE), "bin"),
             os.path.join(os.path.dirname(_HERE), "media-bin"),
             binary_dir()]
    return [os.path.join(r, _exe_name()) for r in roots]


def _resolve_env_path(value, exe_names):
    """环境变量可指文件或目录（目录则在里面找 exe/模型）。"""
    if os.path.isfile(value):
        return value
    if os.path.isdir(value):
        for name in exe_names:
            cand = os.path.join(value, name)
            if os.path.isfile(cand):
                return cand
    return None


def _find_binary():
    """返回 (path, source, env_error)。手动 env 不被自动探测覆盖。"""
    env = os.environ.get("CANVASPR_ASR_BIN")
    if env:
        found = _resolve_env_path(env, [_exe_name(), "whisper-cli",
                                       "whisper-cli.exe"])
        if found:
            return found, "env", None
        return None, "env", (
            f"环境变量 CANVASPR_ASR_BIN 指向的识别程序不存在：{env}。"
            "手动配置不会被自动探测覆盖，请改对路径或删掉该环境变量"
            "后重试。")
    for cand in _binary_candidates():
        if os.path.isfile(cand):
            return cand, "bundled", None
    w = shutil.which("whisper-cli") or shutil.which("whisper-cpp")
    if w:
        return w, "path", None
    return None, None, None


def _model_candidates():
    roots = [model_dir(), os.path.join(_HERE, "models"),
             os.path.join(os.path.dirname(_HERE), "models"),
             os.path.join(_HERE, "bin", "models"),
             os.path.join(os.path.dirname(_HERE), "bin", "models"),
             os.path.join(_HERE, "bin"),
             os.path.join(os.path.dirname(_HERE), "bin")]
    out = []
    for name in _MODEL_PREFERENCE:
        fname = MODEL_CATALOG[name]["file"]
        out += [(name, os.path.join(r, fname)) for r in roots]
    return out


def _find_model():
    """返回 (path, model_name, source, env_error)。"""
    env = os.environ.get("CANVASPR_ASR_MODEL")
    if env:
        if os.path.isfile(env):
            return env, _model_name_of(env), "env", None
        if os.path.isdir(env):
            for name in _MODEL_PREFERENCE:
                cand = os.path.join(env, MODEL_CATALOG[name]["file"])
                if os.path.isfile(cand):
                    return cand, name, "env", None
        return None, None, "env", (
            f"环境变量 CANVASPR_ASR_MODEL 指向的模型不存在：{env}。"
            "手动配置不会被自动探测覆盖，请改对路径或删掉该环境变量"
            "后重试。")
    for name, cand in _model_candidates():
        if os.path.isfile(cand):
            return cand, name, "auto", None
    # 数据目录里任意 ggml-*.bin（用户手动放的其它规格也认）
    md = model_dir()
    if os.path.isdir(md):
        for fname in sorted(os.listdir(md)):
            if fname.startswith("ggml-") and fname.endswith(".bin"):
                path = os.path.join(md, fname)
                return path, _model_name_of(path), "auto", None
    return None, None, None, None


def _model_name_of(path):
    base = os.path.basename(path)
    for name, meta in MODEL_CATALOG.items():
        if meta["file"] == base:
            return name
    return base[5:-4] if base.startswith("ggml-") and \
        base.endswith(".bin") else base


_version_cache = {}


def _file_identity(path):
    try:
        st = os.stat(path)
        return (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    except OSError:
        return (os.path.abspath(path), None, None)

def binary_version(path):
    if not path:
        return None
    # Key by (path,size,mtime): replacing a broken binary at the same
    # path must re-probe, not serve the cached "broken" verdict.
    key = _file_identity(path)
    if key in _version_cache:
        return _version_cache[key]
    ver = None
    try:
        r = subprocess.run([path, "--version"], capture_output=True,
                           text=True, timeout=5)
        text = (r.stdout or "") + (r.stderr or "")
        m = re.search(r"whisper\.cpp version:\s*(\S+)", text)
        ver = m.group(1) if m else (text.strip().splitlines() or [None])[0]
        if r.returncode != 0 and not m:
            ver = None
    except Exception:
        ver = None
    if len(_version_cache) > 32:
        _version_cache.clear()
    _version_cache[key] = ver
    return ver


def _catalog_status():
    md = model_dir()
    out = []
    for name in _MODEL_PREFERENCE:
        meta = MODEL_CATALOG[name]
        dest = os.path.join(md, meta["file"])
        installed = os.path.isfile(dest) and \
            os.path.getsize(dest) == meta["bytes"]
        part = dest + ".part"
        partial = os.path.getsize(part) if os.path.isfile(part) else 0
        out.append({"name": name, "file": meta["file"],
                    "bytes": meta["bytes"],
                    "size_mb": round(meta["bytes"] / 1048576, 1),
                    "sha256": meta["sha256"], "label": meta["label"],
                    "installed": installed, "path": dest,
                    "partial_bytes": partial,
                    "resumable": 0 < partial < meta["bytes"],
                    "download_pct": round(100.0 * partial / meta["bytes"], 1)
                    if partial else (100.0 if installed else 0.0),
                    "default": name == DEFAULT_MODEL})
    return out


def detect(probe_version=True):
    """探测本地 ASR 可用性（自动接入入口，GUI 启动/CLI status 用）。

    返回结构化状态：ok/state/binary/model/guide/catalog。
    state: ready / no_binary / no_model / env_invalid / binary_broken。
    """
    binary, bin_src, bin_err = _find_binary()
    model, model_name, model_src, model_err = _find_model()
    ffmpeg = engine.ffmpeg_path()
    status = {
        "ok": False, "state": "no_binary", "message": "",
        "binary": binary, "binary_source": bin_src,
        "binary_version": None,
        "model": model, "model_name": model_name,
        "model_source": model_src,
        "model_bytes": os.path.getsize(model) if model else None,
        "data_dir": data_dir(), "model_dir": model_dir(),
        "binary_dir": binary_dir(),
        "ffmpeg": ffmpeg, "guide": None,
        "openasr": openasr_status(),
        "catalog": _catalog_status(),
        "default_model": DEFAULT_MODEL,
    }
    if bin_err or model_err:
        status["state"] = "env_invalid"
        status["message"] = bin_err or model_err
        status["guide"] = GUIDE
        return status
    if not binary:
        status["message"] = "未检测到本地语音识别程序 whisper-cli"
        status["guide"] = GUIDE
        return status
    if probe_version:
        status["binary_version"] = binary_version(binary)
        if status["binary_version"] is None:
            status["state"] = "binary_broken"
            status["message"] = (
                f"识别程序无法运行：{binary}（--version 无响应）。"
                "Windows 上多半是缺 VC++ 运行库或同目录 ggml*.dll，"
                "请补齐后重试，或删掉该文件重新一键下载。")
            status["guide"] = GUIDE
            return status
    if not model:
        status["state"] = "no_model"
        status["message"] = "识别程序已就绪，但模型还没下载"
        status["guide"] = GUIDE
        return status
    if not ffmpeg:
        status["state"] = "no_ffmpeg"
        status["message"] = "缺少 ffmpeg，无法抽取音频。" + engine.TOOL_GUIDE
        status["guide"] = GUIDE
        return status
    status["ok"] = True
    status["state"] = "ready"
    status["message"] = (f"本地语音识别已就绪：whisper.cpp "
                         f"{status['binary_version'] or ''} + "
                         f"{model_name} 模型（本机识别，不上传）")
    return status


def ensure_model(model_name=DEFAULT_MODEL):
    """下载引导结构（不下载）：告诉调用方缺什么、要下多大、下到哪。

    GUI 拿它渲染一键下载卡；真正下载走 download_model() 显式调用。
    """
    if model_name not in MODEL_CATALOG:
        raise ASRError(f"未知模型：{model_name}，可选："
                       + "、".join(_MODEL_PREFERENCE))
    st = detect()
    meta = MODEL_CATALOG[model_name]
    dest = os.path.join(model_dir(), meta["file"])
    return {
        "ready": st["ok"], "state": st["state"], "message": st["message"],
        "need_binary": st["binary"] is None,
        "need_model": st["model"] is None,
        "model": {"name": model_name, "file": meta["file"],
                  "bytes": meta["bytes"],
                  "size_mb": round(meta["bytes"] / 1048576, 1),
                  "sha256": meta["sha256"], "label": meta["label"],
                  "url": _download_url(meta["file"]), "dest": dest},
        "binary_dir": binary_dir(), "model_dir": model_dir(),
        "guide": GUIDE,
        "action_text": ("点「一键下载模型」开始下载（约 "
                        f"{round(meta['bytes'] / 1048576)}MB，断点续传、"
                        "校验后自动接入）" if st["model"] is None
                        else "模型已就绪，可直接识别"),
    }


def _download_url(fname):
    base = os.environ.get("CANVASPR_ASR_DOWNLOAD_BASE") or \
        DEFAULT_DOWNLOAD_BASE
    if not base.lower().startswith(("https://", "http://")):
        raise ASRError(
            f"下载镜像地址不对：{base}。CANVASPR_ASR_DOWNLOAD_BASE "
            "须为 http:// 或 https:// 地址（file:// 等不接受）。")
    return base.rstrip("/") + "/" + fname

def _check_disk_space(dest_dir, needed_bytes, label):
    """Fail before a 181MB download, not at 99% with ENOSPC."""
    import shutil as _sh
    try:
        os.makedirs(dest_dir, exist_ok=True)
        free = _sh.disk_usage(dest_dir).free
    except OSError:
        return
    if free < needed_bytes:
        raise ASRError(
            f"磁盘空间不足：{label}需约 {needed_bytes // 1048576}MB，"
            f"{dest_dir} 所在盘只剩约 {free // 1048576}MB，"
            "请清理空间后重试。")


# ---------------- 显式下载（断点续传 + sha256 校验 + 进度回调） ----------------

def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_file(url, dest, expected_bytes, expected_sha256,
                   progress_cb=None, timeout=60, label="文件"):
    """下载到 dest：.part 断点续传（Range），大小+sha256 校验后
    原子改名。已存在且校验通过则直接返回（不重复下载）。"""
    if os.path.isfile(dest) and os.path.getsize(dest) == expected_bytes \
            and _sha256_file(dest) == expected_sha256:
        return {"path": dest, "bytes": expected_bytes,
                "sha256": expected_sha256, "cached": True}
    dest_dir = os.path.dirname(os.path.abspath(dest))
    os.makedirs(dest_dir, exist_ok=True)
    _check_disk_space(dest_dir, max(0, expected_bytes -
                                    (os.path.getsize(dest + ".part")
                                     if os.path.isfile(dest + ".part")
                                     else 0)), label)
    part = dest + ".part"
    if progress_cb:  # immediate first paint, incl. resumed offset
        have0 = os.path.getsize(part) if os.path.isfile(part) else 0
        progress_cb({"downloaded": have0, "total": expected_bytes,
                     "pct": round(100.0 * have0 / expected_bytes, 1)
                     if expected_bytes else None})
    have = os.path.getsize(part) if os.path.isfile(part) else 0
    if have > expected_bytes:
        os.remove(part)
        have = 0
    headers = {"User-Agent": "DayCut-ASR/3.2.1"}
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 416 and have == expected_bytes:
            resp = None  # 已下完，只差校验改名
        else:
            raise ASRError(
                f"{label}下载失败（HTTP {e.code}）：{url}。"
                "请检查网络，或设 CANVASPR_ASR_DOWNLOAD_BASE 为镜像"
                "地址后重试（已下载部分保留，可断点续传）。")
    except (urllib.error.URLError, OSError) as e:
        raise ASRError(
            f"{label}下载失败（网络不通）：{url}（{e}）。"
            "请检查网络，或设 CANVASPR_ASR_DOWNLOAD_BASE 为镜像地址"
            "后重试（已下载部分保留，可断点续传）。")
    if resp is not None:
        with resp:
            # 服务器忽略 Range 时返回 200 全量：从头写
            if have and getattr(resp, "status", 200) == 200:
                have = 0
            elif have:
                # 206 必须真从 have 处续：Content-Range 对不上就重下，
                # 否则拼出大小对、内容错位的文件（sha 校验才发现）。
                cr = (resp.headers.get("Content-Range") or "")
                m = re.match(r"bytes (\d+)-", cr)
                if not m or int(m.group(1)) != have:
                    resp.close()
                    os.remove(part)  # 续传偏移不可信：清掉重下
                    return _download_file(url, dest, expected_bytes,
                                          expected_sha256, progress_cb,
                                          timeout, label)
            mode = "ab" if have else "wb"
            done = have
            last_report = 0.0
            try:
                with open(part, mode) as f:
                    while True:
                        chunk = resp.read(1 << 18)
                        if not chunk:
                            break
                        if done + len(chunk) > expected_bytes:
                            # 镜像返回超量数据：立刻停，不把磁盘写满
                            raise ASRError(
                                f"{label}下载数据超过预期大小"
                                f"（{expected_bytes} 字节），已中止。"
                                "镜像可能不对，请换回官方地址。")
                        f.write(chunk)
                        done += len(chunk)
                        if progress_cb and \
                                time.time() - last_report >= 0.25:
                            last_report = time.time()
                            progress_cb({
                                "downloaded": done,
                                "total": expected_bytes,
                                "pct": round(100.0 * done /
                                             expected_bytes, 1)
                                if expected_bytes else None})
                    f.flush(); os.fsync(f.fileno())
            except ASRError:
                raise
            except OSError as e:
                raise ASRError(
                    f"{label}下载中断（{e}），已保留 {done} 字节，"
                    "重新点下载可断点续传。")
    size = os.path.getsize(part) if os.path.isfile(part) else 0
    if size != expected_bytes:
        raise ASRError(
            f"{label}下载不完整：应为 {expected_bytes} 字节，实际 "
            f"{size} 字节。已保留部分文件，重新点下载可断点续传。")
    digest = _sha256_file(part)
    if digest != expected_sha256:
        os.remove(part)
        raise ASRError(
            f"{label}校验失败（sha256 不符），已删除坏文件请重新下载。"
            "若反复失败，可能是镜像文件不对，请换回官方地址。")
    os.replace(part, dest)
    if progress_cb:
        progress_cb({"downloaded": expected_bytes,
                     "total": expected_bytes, "pct": 100.0})
    return {"path": dest, "bytes": expected_bytes,
            "sha256": expected_sha256, "cached": False}


def download_model(model_name=DEFAULT_MODEL, progress_cb=None,
                   timeout=60):
    """显式下载识别模型到数据目录（不静默、不塞安装包）。"""
    if model_name not in MODEL_CATALOG:
        raise ASRError(f"未知模型：{model_name}，可选："
                       + "、".join(_MODEL_PREFERENCE))
    meta = MODEL_CATALOG[model_name]
    dest = os.path.join(model_dir(), meta["file"])
    r = _download_file(_download_url(meta["file"]), dest, meta["bytes"],
                       meta["sha256"], progress_cb, timeout,
                       label=f"模型 {model_name}")
    return {"model": model_name, **r, "status": detect()}


def _platform_key():
    import platform
    machine = platform.machine().lower()
    if os.name == "nt" and machine in ("amd64", "x86_64"):
        return "win-x64"
    if sys.platform.startswith("linux") and machine in ("x86_64", "amd64"):
        return "linux-x64"
    return None


def download_binary(progress_cb=None, timeout=60):
    """显式下载 whisper.cpp 官方预编译二进制到数据目录 asr/bin。

    只解出 whisper-cli 必需子集；Windows 另需 VC++ 运行库
    （随包附带优先，缺失时 detect 会中文提示）。macOS 无官方
    CLI 预编译包（只有 xcframework），请用打包版随包二进制或
    自行编译后设 CANVASPR_ASR_BIN。
    """
    key = _platform_key()
    if key is None:
        raise ASRError(
            "当前平台没有 whisper.cpp 官方预编译包可一键下载"
            "（仅 Windows x64 / Linux x64）。请用打包版随包的 "
            "whisper-cli，或自行编译后设环境变量 CANVASPR_ASR_BIN "
            "指向它。")
    meta = BINARY_CATALOG[key]
    dest_dir = binary_dir()
    os.makedirs(dest_dir, exist_ok=True)
    archive = os.path.join(dest_dir, meta["file"])
    r = _download_file(meta["url"], archive, meta["bytes"],
                       meta["sha256"], progress_cb, timeout,
                       label="识别程序 whisper.cpp")
    extracted = []
    if key == "win-x64":
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                base = os.path.basename(info.filename)
                if base in _WIN_BIN_KEEP or \
                        (base.startswith("ggml-cpu-") and
                         base.endswith(".dll")):
                    target = os.path.join(dest_dir, base)
                    with z.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted.append(base)
    else:
        import tarfile
        with tarfile.open(archive, "r:gz") as tf:
            for member in tf.getmembers():
                base = os.path.basename(member.name)
                if base not in _LINUX_BIN_KEEP and not (
                        base.startswith("libggml-cpu-") and
                        base.endswith(".so")):
                    continue
                target = os.path.join(dest_dir, base)
                if member.issym() or member.islnk():
                    # libwhisper.so.1 -> libwhisper.so.1.9.6 这类
                    # 符号链接必须还原，否则动态链接器找不到库
                    link = os.path.basename(member.linkname)
                    if os.path.lexists(target):
                        os.remove(target)
                    os.symlink(link, target)
                    extracted.append(base)
                elif member.isfile():
                    src = tf.extractfile(member)
                    with open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted.append(base)
        exe = os.path.join(dest_dir, "whisper-cli")
        if os.path.isfile(exe):
            os.chmod(exe, 0o755)
    os.remove(archive)
    _version_cache.clear()
    if meta["exe"] not in extracted:
        raise ASRError("识别程序包里没找到 whisper-cli，"
                       "请重新下载或改用打包版随包二进制。")
    return {"platform": key, "binary": os.path.join(dest_dir, meta["exe"]),
            "extracted": sorted(extracted), "cached": r["cached"],
            "status": detect()}


# ---------------- 识别：ffmpeg 抽音频 -> whisper-cli -> 分段 ----------------

_LANG_RE = re.compile(r"^(auto|[a-z]{2,3})$")
_SPECIAL_TOKEN_RE = re.compile(r"^\[_.+\]$")


def _check_language(language):
    lang = str(language or DEFAULT_LANGUAGE).strip().lower()
    if not _LANG_RE.match(lang):
        raise ASRError(f"语言代码不对：{language!r}。"
                       "中文填 zh，英文填 en，自动检测填 auto。")
    return lang


def parse_whisper_json(data):
    """whisper-cli -ojf 全量 JSON -> [{start,end,text,tokens}]。

    纯函数（单测喂假输出走这里）。offsets 单位毫秒；token 级
    时间戳保留（词级对齐/断句拆分用），特殊 token 过滤。
    """
    if isinstance(data, (str, bytes)):
        try:
            data = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            raise ASRError("识别程序输出不是合法 JSON，"
                           "请确认 whisper-cli 版本与模型匹配后重试。")
    if not isinstance(data, dict) or \
            not isinstance(data.get("transcription"), list):
        raise ASRError("识别程序输出格式不对（缺少 transcription 数组），"
                       "请确认 whisper-cli 版本与模型匹配后重试。")
    segments = []
    for item in data["transcription"]:
        if not isinstance(item, dict):
            continue
        offsets = item.get("offsets") or {}
        try:
            start = float(offsets.get("from", 0)) / 1000.0
            end = float(offsets.get("to", 0)) / 1000.0
        except (TypeError, ValueError):
            continue
        text = str(item.get("text") or "").strip()
        tokens = []
        for tok in item.get("tokens") or []:
            if not isinstance(tok, dict):
                continue
            ttext = str(tok.get("text") or "")
            if not ttext or _SPECIAL_TOKEN_RE.match(ttext.strip()):
                continue
            toff = tok.get("offsets") or {}
            try:
                t0 = float(toff.get("from", 0)) / 1000.0
                t1 = float(toff.get("to", 0)) / 1000.0
            except (TypeError, ValueError):
                continue
            tokens.append({"start": round(t0, 3), "end": round(t1, 3),
                           "text": ttext,
                           "p": tok.get("p")})
        if not text and tokens:
            text = "".join(t["text"] for t in tokens).strip()
        if not text:
            continue
        if end <= start:
            end = max([t["end"] for t in tokens] + [start + 0.1])
        segments.append({"start": round(max(0.0, start), 3),
                         "end": round(end, 3), "text": text,
                         "tokens": tokens})
    segments.sort(key=lambda s: (s["start"], s["end"]))
    return segments


def _extract_wav(media_path, wav_path, start=None, duration=None,
                 timeout=300):
    ffmpeg = engine.require_ffmpeg()
    cmd = [ffmpeg, "-y", "-v", "error"]
    if start:
        cmd += ["-ss", f"{float(start):.3f}"]
    cmd += ["-i", media_path]
    if duration:
        cmd += ["-t", f"{float(duration):.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "pcm_s16le", wav_path]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ASRError("抽取音频超时，已中止。素材可能过大或损坏，"
                       "请先截取一段再识别。")
    except OSError as e:
        raise ASRError(f"无法启动 ffmpeg 抽取音频：{e}")
    if r.returncode != 0 or not os.path.isfile(wav_path) or \
            os.path.getsize(wav_path) <= 44:
        reason, key = engine.translate_ffmpeg_error(r.stderr, "抽取音频")
        raise ASRError(f"抽取音频失败：{reason}。"
                       "请确认素材带音轨且文件未损坏。"
                       + (f"关键信息：{key}" if key else ""))


def _run_whisper(binary, model, wav_path, out_base, language, threads,
                 timeout, progress_cb=None, audio_dur=None):
    cmd = [binary, "-m", model, "-f", wav_path, "-l", language,
           "-t", str(threads), "-ojf", "-of", out_base, "-np", "-pp"]
    deadline = time.time() + timeout
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True,
                                errors="replace")
    except OSError as e:
        raise ASRError(f"无法启动识别程序 {binary}：{e}。"
                       "Windows 上多半是缺 VC++ 运行库或同目录 "
                       "ggml*.dll，请补齐后重试。")
    tail = []

    def _reader():
        try:
            for line in proc.stderr:
                tail.append(line.rstrip())
                del tail[:-30]
                if progress_cb:
                    m = re.search(r"progress\s*=\s*(\d+)%", line)
                    if m:
                        progress_cb({"stage": "recognize",
                                     "pct": int(m.group(1))})
        except Exception:
            pass

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()

    def _stdout_reader():
        # whisper 的 progress 回调按 30s 窗触发（短音频只有 100%），
        # 细粒度进度改从 stdout 实时分段行推算：已识别到第几秒。
        try:
            for line in proc.stdout:
                if not progress_cb or not audio_dur:
                    continue
                m = re.search(
                    r"-->\s*(\d+):(\d+):([\d.]+)\]", line)
                if m:
                    done = int(m.group(1)) * 3600 + \
                        int(m.group(2)) * 60 + float(m.group(3))
                    progress_cb({"stage": "recognize",
                                 "pct": min(99, int(
                                     100 * done / audio_dur))})
        except Exception:
            pass

    threading.Thread(target=_stdout_reader, daemon=True).start()
    try:
        proc.wait(timeout=max(1.0, deadline - time.time()))
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        raise ASRError(
            f"语音识别超时（超过 {timeout:.0f} 秒）已中止。"
            "素材较长时请分段识别，或换 base 轻量模型，或调大超时。")
    reader.join(timeout=2)
    if proc.returncode != 0:
        detail = "；".join(tail[-3:])
        raise ASRError(
            f"语音识别失败（识别程序退出码 {proc.returncode}）。"
            "请确认模型文件完整（可删掉后重新一键下载）、"
            "素材带清晰人声。" + (f"关键信息：{detail[:300]}"
                                   if detail else ""))


def transcribe_full(media_path, language=DEFAULT_LANGUAGE, *,
                    start=None, duration=None, threads=None,
                    timeout=None, progress_cb=None):
    """识别一个媒体文件（或其中一段），返回带元信息的结构。

    start/duration 为源媒体秒（只识别片段区间时用）；返回分段
    时间以抽取段起点为 0。音频不上传，全程本机。
    """
    lang = _check_language(language)
    if not media_path or not os.path.isfile(media_path):
        raise ASRError(f"要识别的媒体文件不存在：{media_path}")
    st = detect()
    if not st["ok"]:
        raise ASRError(st["message"] + "。" +
                       (GUIDE["model_text"] if st["state"] == "no_model"
                        else GUIDE["binary_text"]
                        if st["state"] in ("no_binary", "binary_broken")
                        else ""))
    media_dur = None
    try:
        info = engine.probe_media(media_path)
        if not info.get("has_audio"):
            raise ASRError(f"素材没有音轨，无法识别字幕：{media_path}。"
                           "请换带人声的视频/音频素材。")
        media_dur = float(info.get("duration") or 0) or None
    except ASRError:
        raise
    except Exception:
        media_dur = None  # probe 失败交给 ffmpeg 抽取时报错
    seg_dur = duration or (media_dur - (start or 0)
                           if media_dur else None)
    if timeout is None:
        # 看门狗：慢 CPU 上 small 约 3 倍实时（VM 实测），留足余量
        timeout = max(180.0, (seg_dur or 60) * 4 + 60)
    if threads is None:
        threads = max(1, min(8, os.cpu_count() or 4))
    tmpdir = tempfile.mkdtemp(prefix="daycut-asr-")
    t0 = time.time()
    try:
        if progress_cb:
            progress_cb({"stage": "extract", "pct": None})
        wav_path = os.path.join(tmpdir, "audio.wav")
        _extract_wav(media_path, wav_path, start, duration,
                     timeout=min(600.0, timeout))
        out_base = os.path.join(tmpdir, "result")
        _run_whisper(st["binary"], st["model"], wav_path, out_base,
                     lang, threads, timeout, progress_cb,
                     audio_dur=seg_dur)
        json_path = out_base + ".json"
        if not os.path.isfile(json_path):
            raise ASRError("识别程序没有产出结果文件，"
                           "请确认模型与识别程序版本匹配后重试。")
        with open(json_path, encoding="utf-8") as f:
            segments = parse_whisper_json(f.read())
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if not segments:
        raise ASRError("没有识别到人声（结果为空）。请确认素材里有"
                       "清晰说话声、音量正常，或换一段再试。")
    return {"segments": segments, "language": lang,
            "model": st["model_name"], "model_path": st["model"],
            "binary": st["binary"],
            "binary_version": st["binary_version"],
            "media": os.path.abspath(media_path),
            "source_start": float(start or 0),
            "elapsed_s": round(time.time() - t0, 2)}


def transcribe(media_path, language=DEFAULT_LANGUAGE, **kw):
    """识别 -> [{start,end,text,tokens}]（秒，抽取段起点为 0）。"""
    return transcribe_full(media_path, language, **kw)["segments"]


# ---------------- 断句合并（字幕可读性策略） ----------------

_SENT_END = "。！？!?…"
_CLAUSE_PUNCT = "。！？!?；;，,、：:"
_CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")


def _join_text(a, b):
    if not a:
        return b
    if not b:
        return a
    if a[-1] in _CLAUSE_PUNCT or _CJK_RE.search(a[-1]) or \
            _CJK_RE.search(b[0]):
        return a + b
    return a + " " + b


def _split_long_segment(seg, max_chars, max_dur):
    """过长段按标点拆，时间优先用 token 时间戳、否则按字数比例。"""
    text = seg["text"]
    dur = seg["end"] - seg["start"]
    if len(text) <= max_chars and dur <= max_dur:
        return [seg]
    # 找拆分点：句末标点优先，其次逗号类，位置尽量靠中间
    best = None
    for i, ch in enumerate(text[:-1]):
        if ch in _CLAUSE_PUNCT and i + 1 >= 4 and \
                len(text) - i - 1 >= 4:
            weight = 0 if ch in _SENT_END else 1
            cand = (weight, abs(len(text) / 2 - i), i + 1)
            if best is None or cand < best:
                best = cand
    if best is None:
        if len(text) <= max_chars:
            return [seg]  # 长停顿段无标点可拆，保留
        cut = max_chars
    else:
        cut = best[2]
    left_text, right_text = text[:cut].strip(), text[cut:].strip()
    if not left_text or not right_text:
        return [seg]
    # token 时间对齐：累计 token 文本长度找 cut 处时间
    split_t = None
    acc = 0
    for tok in seg.get("tokens") or []:
        acc += len(tok["text"].strip())
        if acc >= cut:
            split_t = tok["end"]
            break
    if split_t is None or not (seg["start"] < split_t < seg["end"]):
        split_t = seg["start"] + dur * cut / max(1, len(text))
    left = {"start": seg["start"], "end": round(split_t, 3),
            "text": left_text, "speaker": seg.get("speaker"),
            "tokens": [t for t in seg.get("tokens") or []
                       if t["end"] <= split_t + 0.001]}
    right = {"start": round(split_t, 3), "end": seg["end"],
             "text": right_text, "speaker": seg.get("speaker"),
             "tokens": [t for t in seg.get("tokens") or []
                        if t["end"] > split_t + 0.001]}
    return (_split_long_segment(left, max_chars, max_dur) +
            _split_long_segment(right, max_chars, max_dur))


def normalize_segments(segments, max_chars=42, max_dur=7.0,
                       min_dur=0.9, merge_gap=0.6):
    """断句合并：句末拆分 -> 过长拆分 -> 过短合并 -> 时间规整。

    标点保留；合并只跨小间隔（<=merge_gap）且合并后不超长；
    输出时间单调不重叠，最短展示时长 min_dur（不侵占下一条）。
    """
    cleaned = []
    for seg in segments or []:
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        try:
            start = float(seg.get("start") or 0)
            end = float(seg.get("end") or start)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(start) and math.isfinite(end)):
            continue  # NaN/Inf 时间戳会毒化整条字幕轨排序与落轨
        if end <= start:
            end = start + 0.1
        cleaned.append({"start": start, "end": end, "text": text,
                        "speaker": seg.get("speaker"),
                        "tokens": list(seg.get("tokens") or [])})
    cleaned.sort(key=lambda s: (s["start"], s["end"]))
    # 1) 句末标点拆分 + 过长拆分
    split = []
    for seg in cleaned:
        parts = [seg]
        # 先按句末标点切（两侧都够长才切，避免碎句）
        changed = True
        while changed:
            changed = False
            for idx, part in enumerate(parts):
                text = part["text"]
                for i, ch in enumerate(text[:-1]):
                    if ch in _SENT_END and i + 1 >= 4 and \
                            len(text) - i - 1 >= 4:
                        # 直接按标点位置切，时间走 token/比例
                        cut = i + 1
                        dur = part["end"] - part["start"]
                        split_t = None
                        acc = 0
                        for tok in part.get("tokens") or []:
                            acc += len(tok["text"].strip())
                            if acc >= cut:
                                split_t = tok["end"]
                                break
                        if split_t is None or not (
                                part["start"] < split_t < part["end"]):
                            split_t = part["start"] + \
                                dur * cut / max(1, len(text))
                        left = {"start": part["start"],
                                "end": round(split_t, 3),
                                "text": text[:cut].strip(),
                                "speaker": part.get("speaker"),
                                "tokens": [t for t in part["tokens"]
                                           if t["end"] <= split_t + 0.001]}
                        right = {"start": round(split_t, 3),
                                 "end": part["end"],
                                 "text": text[cut:].strip(),
                                 "speaker": part.get("speaker"),
                                 "tokens": [t for t in part["tokens"]
                                            if t["end"] > split_t + 0.001]}
                        parts[idx:idx + 1] = [left, right]
                        changed = True
                        break
                if changed:
                    break
        for part in parts:
            split.extend(_split_long_segment(part, max_chars, max_dur))
    # 2) 过短合并
    merged = []
    for seg in split:
        if merged:
            prev = merged[-1]
            gap = seg["start"] - prev["end"]
            prev_short = (prev["end"] - prev["start"] < min_dur or
                          len(prev["text"]) <= 4)
            seg_short = (seg["end"] - seg["start"] < min_dur or
                         len(seg["text"]) <= 4)
            joined = _join_text(prev["text"], seg["text"])
            if prev.get("speaker") == seg.get("speaker") and \
                    gap <= merge_gap and (prev_short or seg_short) and \
                    seg["end"] - prev["start"] <= max_dur and \
                    len(joined) <= max_chars and \
                    not prev["text"].rstrip().endswith(tuple(_SENT_END)):
                prev["end"] = seg["end"]
                prev["text"] = joined
                prev["tokens"] = prev.get("tokens", []) + \
                    seg.get("tokens", [])
                continue
        merged.append(dict(seg))
    # 3) 时间规整：不重叠 + 最短展示
    out = []
    for i, seg in enumerate(merged):
        start = seg["start"]
        if out and start < out[-1]["end"]:
            start = out[-1]["end"]
        end = max(seg["end"], start + 0.1)
        if end - start < min_dur:
            nxt = merged[i + 1]["start"] if i + 1 < len(merged) else None
            want = start + min_dur
            end = want if nxt is None else max(end, min(want, nxt))
        out.append({"start": round(start, 3), "end": round(end, 3),
                    "text": seg["text"], "speaker": seg.get("speaker"),
                    "tokens": seg.get("tokens", [])})
    return out


# ---------------- 字幕落轨（组合 engine 公开函数，一次撤销步） ----------------

class _OneUndoStep:
    """把多个 engine 操作收成一次撤销步（同 apply_patch 模式）：
    先 _push_history 一次，内层抑制各自的历史/校验，结束统一
    validate，失败 _rollback 到操作前。engine 无此机制时降级为
    多步撤销（不假装一步）。"""

    def __init__(self, p):
        self.p = p
        self.suppress = hasattr(engine, "_HISTORY_SUPPRESS") and \
            hasattr(engine, "_push_history")

    def __enter__(self):
        if self.suppress:
            engine._push_history(self.p)
            engine._HISTORY_SUPPRESS[0] += 1
            if hasattr(engine, "_VALIDATE_SUPPRESS"):
                engine._VALIDATE_SUPPRESS[0] += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.suppress:
            engine._HISTORY_SUPPRESS[0] -= 1
            if hasattr(engine, "_VALIDATE_SUPPRESS"):
                engine._VALIDATE_SUPPRESS[0] -= 1
            if exc_type is not None:
                engine._rollback(self.p)
                return False
            try:
                engine.validate_project(self.p)
            except Exception:
                engine._rollback(self.p)
                raise
        return False


def _subtitle_clips(p):
    t = next((x for x in p["tracks"] if x["kind"] == "subtitle"), None)
    if t is None:
        raise ASRError("工程没有字幕轨，无法落轨（旧工程请先用新版"
                       "DayCut 打开一次自动补轨）。")
    return t, sorted(t["clips"], key=lambda c: int(c["start_f"]))


def subtitle_segments(p):
    """当前字幕轨条目（1 起编号，asr cut --delete-segments 对此编号）。"""
    _t, clips = _subtitle_clips(p)
    return [{"index": i + 1, "id": c["id"],
             "start": round(engine.f2s(p, int(c["start_f"])), 3),
             "end": round(engine.f2s(p, engine.clip_end_f(c)), 3),
             "text": c.get("text", ""),
             "speaker": c.get("speaker"),
             "speaker_label": c.get("speaker_label"),
             "asr": bool(c.get("asr_model"))}
            for i, c in enumerate(clips)]


def _resolve_source(p, media_id, clip_id):
    """返回 (media, clip_or_None, src_start_s, src_end_s, map_fn)。"""
    if clip_id:
        track, clip = engine.find_clip(p, clip_id)
        if track["kind"] in ("title", "subtitle"):
            raise ASRError("标题/字幕片段没有声音，不能识别生成字幕，"
                           "请选视频或音频片段。")
        if clip.get("reverse"):
            raise ASRError("倒放片段不能直接识别生成字幕（时间映射"
                           "镜像会错位），请先取消倒放。")
        if clip.get("speed_curve"):
            raise ASRError("曲线变速片段暂不支持识别字幕落轨"
                           "（时间映射非线性），请先取消曲线变速。")
        media = engine.get_media(p, clip["media_id"])
        if media["kind"] == "image" or not media.get("has_audio"):
            raise ASRError("该片段的媒体没有音轨，无法识别字幕。")
        in_s = engine.f2s(p, int(clip["in_f"]))
        out_s = engine.f2s(p, int(clip["out_f"]))
        speed = float(clip.get("speed") or 1)
        clip_start = engine.f2s(p, int(clip["start_f"]))

        def map_fn(seg_start, seg_end):
            # seg 时间以抽取段（in_s）为 0
            return (clip_start + seg_start / speed,
                    clip_start + seg_end / speed)
        return media, clip, in_s, out_s, map_fn
    if media_id:
        media = engine.get_media(p, media_id)
        if media["kind"] == "image" or not media.get("has_audio"):
            raise ASRError("该媒体没有音轨，无法识别字幕。")
        dur = float(media.get("duration") or 0)
        if dur <= 0:
            raise ASRError("媒体时长未知，无法识别，请重新导入该媒体。")

        def map_fn(seg_start, seg_end):
            return seg_start, seg_end
        return media, None, 0.0, dur, map_fn
    raise ASRError("请指定要识别的片段（clip_id）或媒体（media_id）。")


def plan_transcribe(p, media_id=None, clip_id=None,
                    language=DEFAULT_LANGUAGE, diarize=False, **kw):
    """识别并映射到时间线（不改工程，CLI 无 --apply 预览走这里）。

    diarize=True 走 OpenASR 后端带说话人标记（没装明确报错，
    不假装分离）；普通识别走 whisper.cpp。"""
    media, clip, src_start, src_end, map_fn = _resolve_source(
        p, media_id, clip_id)
    if diarize:
        result = openasr_transcribe_diarize(
            media["path"], start=src_start,
            duration=max(0.1, src_end - src_start), **kw)
        result["language"] = language
    else:
        result = transcribe_full(media["path"], language,
                                 start=src_start,
                                 duration=max(0.1, src_end - src_start),
                                 **kw)
        result["backend"] = "whisper"
    normalized = normalize_segments(result["segments"])
    timeline = []
    for i, seg in enumerate(normalized):
        t_start, t_end = map_fn(seg["start"], seg["end"])
        timeline.append({"index": i + 1,
                         "start": round(t_start, 3),
                         "end": round(max(t_end, t_start + 0.1), 3),
                         "text": seg["text"],
                         "speaker": seg.get("speaker"),
                         "source_start": round(src_start + seg["start"], 3),
                         "source_end": round(src_start + seg["end"], 3)})
    return {"segments": timeline, "raw_count": len(result["segments"]),
            "media_id": media["id"],
            "clip_id": clip["id"] if clip else None,
            "language": result["language"], "model": result["model"],
            "backend": result.get("backend"),
            "speakers": result.get("speakers"),
            "elapsed_s": result["elapsed_s"]}


def apply_segments_to_project(p, plan, fontsize=28, replace=False):
    """把 plan_transcribe 的时间线分段写进字幕轨（一次撤销步）。

    每条字幕带溯源字段 asr_model/asr_src_clip/asr_src_media/
    asr_seg（engine sanitize 不剥离未知字段，存盘/读盘保留）。
    replace=True 时先删掉目标时间范围内旧的 ASR 字幕（手写字幕
    不动），再落新条目，仍同属一次撤销步。
    """
    segments = plan.get("segments") or []
    if not segments:
        raise ASRError("没有可落轨的字幕条目。")
    track, existing = _subtitle_clips(p)
    lo = min(s["start"] for s in segments)
    hi = max(s["end"] for s in segments)
    removed = []
    added = []
    with _OneUndoStep(p):
        if replace:
            for c in list(existing):
                c_lo = engine.f2s(p, int(c["start_f"]))
                c_hi = engine.f2s(p, engine.clip_end_f(c))
                if c.get("asr_model") and c_lo < hi and c_hi > lo:
                    track["clips"].remove(c)
                    removed.append(c["id"])
        for seg in segments:
            clip = engine.add_subtitle(
                p, seg["text"], start=seg["start"],
                duration=max(0.1, seg["end"] - seg["start"]),
                fontsize=fontsize)
            clip["asr_model"] = plan.get("model")
            clip["asr_src_clip"] = plan.get("clip_id")
            clip["asr_src_media"] = plan.get("media_id")
            clip["asr_seg"] = seg["index"]
            if seg.get("speaker") is not None:
                clip["speaker"] = int(seg["speaker"])
                clip["speaker_label"] = speaker_label(seg["speaker"])
            if plan.get("backend"):
                clip["asr_backend"] = plan["backend"]
            added.append(clip["id"])
    return {"added": added, "added_count": len(added),
            "removed": removed, "track": track["id"],
            "segments": segments, "model": plan.get("model"),
            "clip_id": plan.get("clip_id"),
            "media_id": plan.get("media_id")}


def transcribe_to_project(project_or_path, media_id=None, clip_id=None,
                          language=DEFAULT_LANGUAGE, fontsize=28,
                          replace=False, **kw):
    """识别并落字幕轨。传工程 dict 则改 dict（调用方负责存盘）；
    传工程文件路径则加载、落轨、存盘一条龙。"""
    if isinstance(project_or_path, dict):
        p = project_or_path
        plan = plan_transcribe(p, media_id, clip_id, language, **kw)
        return apply_segments_to_project(p, plan, fontsize, replace)
    path = str(project_or_path)
    p = engine.load_project(path)
    plan = plan_transcribe(p, media_id, clip_id, language, **kw)
    result = apply_segments_to_project(p, plan, fontsize, replace)
    saved = engine.save_project(p, path)
    result["saved"] = saved
    result["project"] = os.path.abspath(path)
    return result



# ---------------- OpenASR 借鉴：说话人 SRT + 口播稿对轴 ----------------
# 来源 QuintinShaw/openasr（Apache-2.0 开源核心；模型包各自许可）。
# 本节为自研实现：接口形状对齐其 CLI（transcribe --diarize /
# align --transcript），不复制其 Rust 源码、不分发其模型包。

OPENASR_GUIDE = (
    "说话人分离需要本机 OpenASR（开源本地语音转文字，Apache-2.0）："
    "装好 openasr 命令行并按其引导下载说话人模型包后，DayCut 会"
    "自动探测接入（或设环境变量 DAYCUT_OPENASR_BIN 指向 openasr"
    "程序）。没装时普通识别字幕照常可用，只是没有说话人标记；"
    "口播稿对轴不依赖它，内置对齐可直接用。")

_SPEAKER_PREFIX_RE = re.compile(
    r"^\s*(?:\[\s*(SPEAKER)[ _-]?(\d+)\s*\]|(SPEAKER)[ _-]?(\d+)\s*[:：]|"
    r"\[\s*(说话人|Speaker)\s*(\d+)\s*\]|(说话人|Speaker)\s*(\d+)\s*[:：])\s*",
    re.IGNORECASE)


def parse_speaker_prefix(text):
    """剥字幕行首说话人标记 -> (speaker_index|None, 正文)。

    认 OpenASR 的 [SPEAKER_00] / SPEAKER_00:（0 起）与人读的
    说话人1：/ [Speaker 1]（1 起，内部统一 0 起）。
    """
    m = _SPEAKER_PREFIX_RE.match(str(text or ""))
    if not m:
        return None, str(text or "")
    groups = m.groups()
    # 前两组形态为 SPEAKER_00（0 起），后两组为 说话人N（1 起）
    if groups[0] or groups[2]:
        idx = int(groups[1] or groups[3])
    else:
        idx = max(0, int(groups[5] or groups[7]) - 1)
    return idx, str(text)[m.end():].strip()


def speaker_label(index):
    return f"SPEAKER_{int(index):02d}"


def parse_srt_text(text):
    """SRT 文本 -> [{start,end,text,speaker}]（说话人标记剥进字段）。"""
    out = []
    text = str(text or "").lstrip("\ufeff").replace("\r\n", "\n") \
        .replace("\r", "\n")
    blocks = re.split(r"\n\s*\n", text.strip())
    for block in blocks:
        lines = [ln for ln in block.splitlines() if ln.strip()]
        ti = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if ti is None:
            continue
        a, bb = lines[ti].split("-->", 1)
        bb = bb.strip().split()[0] if bb.strip() else ""
        try:
            start = engine._parse_srt_time(a)
            end = engine._parse_srt_time(bb)
        except Exception:
            continue
        body = "\n".join(lines[ti + 1:]).strip()
        body = re.sub(r"<[^>]+>", "", body)
        speaker, body = parse_speaker_prefix(body)
        if body and end > start:
            out.append({"start": round(start, 3), "end": round(end, 3),
                        "text": body, "speaker": speaker, "tokens": []})
    out.sort(key=lambda s: (s["start"], s["end"]))
    return out


def segments_to_srt(segments, speaker_labels=True):
    """分段 -> SRT 文本；speaker_labels 时带 [SPEAKER_00] 标记
    （OpenASR --diarize 同款形状，可被 parse_srt_text 读回）。"""
    lines = []
    for i, seg in enumerate(segments or [], 1):
        text = str(seg.get("text") or "").strip()
        if speaker_labels and seg.get("speaker") is not None:
            text = f"[{speaker_label(seg['speaker'])}] {text}"
        start = max(0.0, float(seg.get("start") or 0))
        end = max(start + 0.1, float(seg.get("end") or start))
        lines += [str(i),
                  f"{engine._srt_ts(start)} --> {engine._srt_ts(end)}",
                  text or " ", ""]
    return "\n".join(lines)


def _openasr_exe_name():
    return "openasr.exe" if os.name == "nt" else "openasr"


def find_openasr():
    """探测本机 openasr CLI -> (path|None, source, env_error)。

    手动环境变量不被自动探测覆盖（同 whisper 规矩）；不下载、
    不联网，纯本机探测。
    """
    for var in ("DAYCUT_OPENASR_BIN", "CANVASPR_OPENASR_BIN"):
        env = os.environ.get(var)
        if env:
            found = _resolve_env_path(env, [_openasr_exe_name(), "openasr",
                                            "openasr.exe"])
            if found:
                return found, "env", None
            return None, "env", (
                f"环境变量 {var} 指向的 OpenASR 程序不存在：{env}。"
                "手动配置不会被自动探测覆盖，请改对路径或删掉该"
                "环境变量后重试。")
    roots = [_HERE, os.path.dirname(_HERE),
             os.path.join(_HERE, "bin"),
             os.path.join(os.path.dirname(_HERE), "bin"),
             os.path.join(data_dir(), "openasr", "bin"),
             os.path.join(data_dir(), "openasr")]
    for root in roots:
        for name in (_openasr_exe_name(), "openasr", "openasr.exe"):
            cand = os.path.join(root, name)
            if os.path.isfile(cand):
                return cand, "bundled", None
    found = shutil.which("openasr")
    if found:
        return found, "path", None
    return None, None, None


def openasr_status():
    path, source, err = find_openasr()
    return {"available": bool(path), "path": path, "source": source,
            "error": err,
            "guide": None if path else OPENASR_GUIDE,
            "license": "Apache-2.0（开源核心；模型包各自上游许可）",
            "upstream": "https://github.com/QuintinShaw/openasr"}


def _run_openasr(args, timeout, progress_cb=None, stage="openasr"):
    """跑 openasr CLI 出 SRT 并解析。stdin 关闭：首跑下载模型确认
    无法交互时 fail-closed，不静默下载（同 OpenASR 本身规矩）。"""
    if not (isinstance(timeout, (int, float)) and math.isfinite(timeout)
            and timeout > 0):
        raise ASRError("OpenASR 超时参数须为正数秒")
    path, _src, err = find_openasr()
    if err:
        raise ASRError(err)
    if not path:
        raise ASRError(OPENASR_GUIDE)
    if progress_cb:
        progress_cb({"stage": stage, "pct": None})
    try:
        r = subprocess.run([path] + args, capture_output=True, text=True,
                           errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise ASRError(f"OpenASR 处理超时（超过 {timeout:.0f} 秒）已中止，"
                       "请分段处理或调大超时。")
    except OSError as e:
        raise ASRError(f"无法启动 OpenASR 程序 {path}：{e}")
    out_srt = args[args.index("-o") + 1] if "-o" in args else None
    text = ""
    if out_srt and os.path.isfile(out_srt):
        if os.path.getsize(out_srt) > 64 * 1024 * 1024:
            raise ASRError("OpenASR 输出字幕文件过大（超过 64MB），已拒绝解析")
        with open(out_srt, encoding="utf-8", errors="replace") as f:
            text = f.read()
    if "-->" not in text and "-->" in (r.stdout or ""):
        text = r.stdout
    segments = parse_srt_text(text)
    if r.returncode != 0 or not segments:
        tail = "；".join((r.stderr or r.stdout or "").strip()
                          .splitlines()[-3:])
        raise ASRError(
            "OpenASR 未产出可用字幕（退出码 "
            f"{r.returncode}）。多半是模型包未下载：请先在终端跑一次 "
            "openasr 按引导确认下载模型（DayCut 不静默下载）。"
            + (f"关键信息：{tail[:300]}" if tail else ""))
    return segments


def openasr_transcribe_diarize(media_path, start=None, duration=None,
                               timeout=None, progress_cb=None):
    """OpenASR 后端：识别 + 说话人分离 -> 带 speaker 的分段。"""
    if timeout is None:
        timeout = max(300.0, (duration or 60) * 4 + 120)
    tmpdir = tempfile.mkdtemp(prefix="daycut-openasr-")
    t0 = time.time()
    try:
        wav = os.path.join(tmpdir, "audio.wav")
        _extract_wav(media_path, wav, start, duration,
                     timeout=min(600.0, timeout))
        out = os.path.join(tmpdir, "result.srt")
        segments = _run_openasr(
            ["transcribe", wav, "-f", "srt", "--diarize", "-o", out],
            timeout, progress_cb, stage="diarize")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    speakers = sorted({s["speaker"] for s in segments
                       if s.get("speaker") is not None})
    return {"segments": segments, "speakers": speakers,
            "backend": "openasr", "model": "openasr-diarize",
            "elapsed_s": round(time.time() - t0, 2)}


def openasr_align(media_path, script_text, start=None, duration=None,
                  timeout=None, progress_cb=None):
    """OpenASR 后端：口播稿强制对齐（其 Qwen3-ForcedAligner 包）。"""
    if timeout is None:
        timeout = max(300.0, (duration or 60) * 4 + 120)
    tmpdir = tempfile.mkdtemp(prefix="daycut-openasr-")
    t0 = time.time()
    try:
        wav = os.path.join(tmpdir, "audio.wav")
        _extract_wav(media_path, wav, start, duration,
                     timeout=min(600.0, timeout))
        script = os.path.join(tmpdir, "script.txt")
        with open(script, "w", encoding="utf-8") as f:
            f.write(script_text)
        out = os.path.join(tmpdir, "result.srt")
        segments = _run_openasr(
            ["align", wav, "--transcript", script, "-f", "srt",
             "-o", out], timeout, progress_cb, stage="align")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return {"segments": segments, "backend": "openasr",
            "model": "openasr-align",
            "elapsed_s": round(time.time() - t0, 2)}


# ---- 内置稿子对轴（自研重写：token 时间戳 + 单调文本对齐） ----

def split_manuscript(script_text, max_chars=42):
    """口播稿 -> 字幕条目文本：按行、句末标点切，过长按逗号再切。"""
    cues = []
    for line in str(script_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        # 稿子自带说话人标记时剥进字段（对轴后落 speaker）
        speaker, line = parse_speaker_prefix(line)
        parts = re.split(r"(?<=[。！？!?…])", line)
        for part in parts:
            part = part.strip()
            while len(part) > max_chars:
                cut = max(part.rfind(ch, 4, max_chars + 1)
                          for ch in "，,、；;：:")
                if cut < 4:
                    cut = max_chars - 1
                cues.append({"text": part[:cut + 1].strip(),
                             "speaker": speaker})
                part = part[cut + 1:].strip()
            if part:
                cues.append({"text": part, "speaker": speaker})
    return [c for c in cues if c["text"]]


def _norm_chars(text):
    """对齐用规范化字符：只留文字/数字（去标点空白），小写。"""
    return [ch.lower() for ch in str(text or "")
            if ch.isalnum()]


def _token_char_timeline(segments):
    """ASR 分段 -> [(规范化字符, start, end)] 逐字时间轴。

    有 token 时间戳用 token（词内按字均分）；没有则整段按字均分。
    """
    timeline = []
    for seg in segments or []:
        tokens = seg.get("tokens") or []
        if tokens:
            for tok in tokens:
                chars = _norm_chars(tok.get("text"))
                if not chars:
                    continue
                t0, t1 = float(tok["start"]), float(tok["end"])
                step = max(0.01, (t1 - t0) / len(chars))
                for i, ch in enumerate(chars):
                    timeline.append((ch, t0 + i * step,
                                     t0 + (i + 1) * step))
        else:
            chars = _norm_chars(seg.get("text"))
            if not chars:
                continue
            t0, t1 = float(seg["start"]), float(seg["end"])
            step = max(0.01, (t1 - t0) / len(chars))
            for i, ch in enumerate(chars):
                timeline.append((ch, t0 + i * step, t0 + (i + 1) * step))
    timeline.sort(key=lambda x: x[1])
    return timeline


def align_manuscript(script_text, asr_segments, max_chars=42):
    """现成口播稿对齐 ASR 时间轴 -> 带时间的字幕条目（纯函数）。

    原理（借鉴 OpenASR align 的接口与目标，算法自研）：稿子文本
    是准的、时间从 ASR token 时间戳来；两串规范化字符做单调
    序列对齐（SequenceMatcher 匹配块），匹配字锚定时间，未匹配
    字在锚点间按字数插值，首尾按平均字时长外推。覆盖率太低
    （稿子与音频对不上）明确报错，不编时间轴。
    """
    import difflib
    cues = split_manuscript(script_text, max_chars=max_chars)
    if not cues:
        raise ASRError("口播稿是空的：请粘贴要对齐的稿子文字"
                       "（一行一句或整段都可以）。")
    timeline = _token_char_timeline(asr_segments)
    if not timeline:
        raise ASRError("没有可对齐的识别时间轴：请确认素材里有清晰"
                       "人声，或先跑一次识别字幕。")
    script_chars, cue_spans = [], []
    for cue in cues:
        chars = _norm_chars(cue["text"])
        cue_spans.append((len(script_chars),
                           len(script_chars) + len(chars)))
        script_chars.extend(chars)
    if not script_chars:
        raise ASRError("口播稿里没有可对齐的文字（只有标点/空白）。")
    asr_chars = [c for c, _s, _e in timeline]
    matcher = difflib.SequenceMatcher(a=script_chars, b=asr_chars,
                                      autojunk=False)
    anchors = {}  # script 下标 -> (start, end)
    matched = 0
    for a0, b0, size in matcher.get_matching_blocks():
        for k in range(size):
            anchors[a0 + k] = (timeline[b0 + k][1], timeline[b0 + k][2])
            matched += 1
    coverage = matched / len(script_chars)
    if coverage < 0.2:
        raise ASRError(
            f"口播稿与音频对不上（文字匹配率仅 {coverage:.0%}）："
            "请确认稿子就是这段口播的内容、语言一致，"
            "或先用识别字幕看音频实际说了什么。")
    total_start, total_end = timeline[0][1], timeline[-1][2]
    avg_char = max(0.05, (total_end - total_start) /
                   max(1, len(asr_chars)))
    anchor_idx = sorted(anchors)

    import bisect
    def char_time(i):
        if i in anchors:
            return anchors[i]
        pos = bisect.bisect_left(anchor_idx, i)
        prev = anchor_idx[pos - 1] if pos > 0 else None
        nxt = anchor_idx[pos] if pos < len(anchor_idx) else None
        if prev is not None and nxt is not None:
            t_prev, t_next = anchors[prev][1], anchors[nxt][0]
            frac = (i - prev) / (nxt - prev)
            t = t_prev + max(0.0, t_next - t_prev) * frac
            return t, t + avg_char
        if prev is not None:
            t = anchors[prev][1] + (i - prev - 1) * avg_char
            return t, t + avg_char
        t = max(0.0, anchors[nxt][0] - (nxt - i) * avg_char)
        return t, t + avg_char

    out = []
    for cue, (a0, a1) in zip(cues, cue_spans):
        if a1 <= a0:
            continue
        start = char_time(a0)[0]
        end = char_time(a1 - 1)[1]
        out.append({"start": round(max(0.0, start), 3),
                    "end": round(max(end, start + 0.1), 3),
                    "text": cue["text"], "speaker": cue.get("speaker"),
                    "tokens": []})
    # 时间单调规整：不重叠、最短展示（同 normalize 口径）
    for i in range(1, len(out)):
        if out[i]["start"] < out[i - 1]["end"]:
            out[i]["start"] = out[i - 1]["end"]
            out[i]["end"] = max(out[i]["end"], out[i]["start"] + 0.1)
    return {"segments": out, "coverage": round(coverage, 3),
            "matched_chars": matched, "script_chars": len(script_chars),
            "backend": "builtin"}


def plan_align(p, script_text, media_id=None, clip_id=None,
               language=DEFAULT_LANGUAGE, backend="auto", **kw):
    """口播稿对轴并映射到时间线（不改工程）。

    backend: auto（装了 OpenASR 先走其强制对齐，失败回退内置
    并在 warning 明示）/ builtin（whisper+单调对齐）/ openasr
    （没装直接中文报错，不回退）。
    """
    if backend not in ("auto", "builtin", "openasr"):
        raise ASRError(f"对轴后端不对：{backend}（auto/builtin/openasr）")
    if not str(script_text or "").strip():
        raise ASRError("口播稿是空的：请粘贴要对齐的稿子文字。")
    media, clip, src_start, src_end, map_fn = _resolve_source(
        p, media_id, clip_id)
    dur = max(0.1, src_end - src_start)
    warning = None
    result = None
    if backend in ("auto", "openasr") and find_openasr()[0]:
        try:
            result = openasr_align(media["path"], script_text,
                                   start=src_start, duration=dur, **kw)
        except ASRError:
            if backend == "openasr":
                raise
            warning = ("本机 OpenASR 对齐未成功，已回退内置对齐"
                       "（whisper 时间戳+文本对齐）。")
            result = None
    elif backend == "openasr":
        raise ASRError(OPENASR_GUIDE)
    if result is None:
        rec = transcribe_full(media["path"], language, start=src_start,
                              duration=dur, **kw)
        aligned = align_manuscript(script_text, rec["segments"])
        result = {"segments": aligned["segments"], "backend": "builtin",
                  "model": rec["model"], "elapsed_s": rec["elapsed_s"],
                  "coverage": aligned["coverage"]}
    timeline = []
    for i, seg in enumerate(result["segments"]):
        t_start, t_end = map_fn(seg["start"], seg["end"])
        timeline.append({"index": i + 1,
                         "start": round(t_start, 3),
                         "end": round(max(t_end, t_start + 0.1), 3),
                         "text": seg["text"],
                         "speaker": seg.get("speaker"),
                         "source_start": round(src_start + seg["start"], 3),
                         "source_end": round(src_start + seg["end"], 3)})
    return {"segments": timeline, "raw_count": len(timeline),
            "media_id": media["id"],
            "clip_id": clip["id"] if clip else None,
            "language": language, "model": result.get("model"),
            "backend": result.get("backend"), "warning": warning,
            "coverage": result.get("coverage"),
            "elapsed_s": result.get("elapsed_s")}


# ---------------- Descript 式改文字稿剪视频 ----------------

def _merge_ranges(ranges_f):
    """帧区间合并（重叠/相邻并一段），返回排序后的 [(s,e)]。"""
    merged = []
    for s, e in sorted(ranges_f):
        if e <= s:
            continue
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def plan_cut_ranges(p, delete_segments=None, delete_texts=None,
                    keep_ranges=None, pad=0.0):
    """纯计算：要删的时间区间（帧）。不改工程。

    delete_segments: 字幕轨 1 起编号列表（subtitle_segments 的 index）
    delete_texts:    按字幕文本子串匹配（删掉含该文字的条目）
    keep_ranges:     [(start_s,end_s)] 只保留这些区间，其余全删
                     （范围为工程总时长内补集）
    pad:             每段两端外扩秒数（吃掉句间气口，默认 0）
    """
    pad_f = engine.s2f(p, max(0.0, float(pad or 0)))
    ranges = []
    picked = []
    if keep_ranges:
        total_f = engine.s2f(p, engine.project_duration(p))
        keeps = _merge_ranges(
            [(engine.s2f(p, float(a)), engine.s2f(p, float(b)))
             for a, b in keep_ranges])
        cursor = 0
        for s, e in keeps:
            if s > cursor:
                ranges.append((cursor, min(s, total_f)))
            cursor = max(cursor, e)
        if cursor < total_f:
            ranges.append((cursor, total_f))
        picked = [{"keep": [round(engine.f2s(p, s), 3),
                            round(engine.f2s(p, e), 3)]}
                  for s, e in keeps]
    else:
        subs = subtitle_segments(p)
        chosen = {}
        for idx in delete_segments or []:
            if not isinstance(idx, int) or isinstance(idx, bool) or \
                    not (1 <= idx <= len(subs)):
                raise ASRError(
                    f"字幕编号不对：{idx!r}（当前共 {len(subs)} 条，"
                    f"编号 1~{len(subs)}，先用 subtitle list 查看）。")
            chosen[idx] = subs[idx - 1]
        for text in delete_texts or []:
            needle = str(text).strip()
            if not needle:
                raise ASRError("要删除的文字不能为空。")
            hits = [s for s in subs if needle in s["text"]]
            if not hits:
                raise ASRError(f"没有字幕包含文字「{needle}」，"
                               "请核对字幕列表后重试。")
            for s in hits:
                chosen[s["index"]] = s
        if not chosen:
            raise ASRError("请指定要删的字幕编号或文字，"
                           "例如 --delete-segments 1,3,5。")
        for idx in sorted(chosen):
            s = chosen[idx]
            ranges.append((engine.s2f(p, s["start"]),
                           engine.s2f(p, s["end"])))
            picked.append(s)
    if pad_f:
        ranges = [(max(0, s - pad_f), e + pad_f) for s, e in ranges]
    merged = _merge_ranges(ranges)
    if not merged:
        raise ASRError("计算出的删除区间为空，没有可剪的内容。")
    return {"ranges_f": merged,
            "ranges": [{"start": round(engine.f2s(p, s), 3),
                        "end": round(engine.f2s(p, e), 3),
                        "start_f": s, "end_f": e}
                       for s, e in merged],
            "picked": picked,
            "delete_seconds": round(
                sum(engine.f2s(p, e - s) for s, e in merged), 3)}


def _cut_one_range(p, start_f, end_f, ripple=True):
    """删掉 [start_f,end_f) 并（可选）全轨波纹左移。调用方须已在
    _OneUndoStep 内且 magnetic 已临时关闭（防主轨自动 repack 与
    全轨波纹双重移位）。返回统计。"""
    dur_f = end_f - start_f
    removed_clips = []
    dropped_transitions = []
    # 1) 与区间相交的片段：在边界处分割，中间段删除。
    #    先收集 id 再逐个处理（分割会改变轨道内容）。
    target_ids = []
    for t in p["tracks"]:
        for c in t["clips"]:
            if int(c["start_f"]) < end_f and \
                    engine.clip_end_f(c) > start_f:
                target_ids.append(c["id"])
    for cid in target_ids:
        try:
            _t, c = engine.find_clip(p, cid)
        except ValueError:
            continue
        # 右边界先切（切完左段仍含左边界），再切左边界
        for boundary in (end_f, start_f):
            _t, c = engine.find_clip(p, cid)
            s, e = int(c["start_f"]), engine.clip_end_f(c)
            if s + 1 <= boundary <= e - 1:
                # 分割点落在转场重叠区时 split_clip 会拒绝：
                # 先摘掉压住分割点的转场（记账回报，不静默）
                for tr in list(p.get("transitions", [])):
                    d = int(tr["duration_f"])
                    if (tr["clip_a"] == cid and boundary > e - d) or \
                            (tr["clip_b"] == cid and boundary < s + d):
                        p["transitions"].remove(tr)
                        dropped_transitions.append(tr.get("id"))
                engine.split_clip(p, cid, engine.f2s(p, boundary))
    # 2) 删除完全落在区间内的片段（含被删字幕本身）
    for t in p["tracks"]:
        for c in list(t["clips"]):
            if int(c["start_f"]) >= start_f and \
                    engine.clip_end_f(c) <= end_f:
                removed_clips.append(c["id"])
                engine.remove_clip(p, c["id"], ripple=False)
    # 3) 波纹：区间之后所有片段/标记左移 dur_f（全轨同步，
    #    字幕/标题/B-roll/配乐一起跟，口播与画面不脱节）
    shifted = 0
    if ripple and dur_f > 0:
        for t in p["tracks"]:
            for c in t["clips"]:
                if int(c["start_f"]) >= end_f:
                    c["start_f"] = int(c["start_f"]) - dur_f
                    if hasattr(engine, "_sync_mirrors"):
                        engine._sync_mirrors(p, c)
                    shifted += 1
            t["clips"].sort(key=lambda z: int(z["start_f"]))
        markers = []
        for mk in p.get("markers", []):
            f = int(mk.get("f", 0))
            if start_f <= f < end_f:
                continue
            if f >= end_f:
                mk = {**mk, "f": f - dur_f}
            markers.append(mk)
        p["markers"] = markers
        beats = p.get("beats")
        if isinstance(beats, dict) and isinstance(
                beats.get("beats_s"), list):
            lo_s, hi_s = engine.f2s(p, start_f), engine.f2s(p, end_f)
            dur_s = engine.f2s(p, dur_f)
            beats["beats_s"] = [
                round(b - dur_s, 3) if b >= hi_s else b
                for b in beats["beats_s"]
                if not (lo_s <= b < hi_s)]
        # 转场几何被波纹打坏的摘掉（两端同移的不受影响）
        idx = {c["id"]: c for t in p["tracks"] for c in t["clips"]}
        kept = []
        for tr in p.get("transitions", []):
            a, b = idx.get(tr.get("clip_a")), idx.get(tr.get("clip_b"))
            if a is None or b is None:
                dropped_transitions.append(tr.get("id"))
                continue
            if tr.get("type") != "fade" and \
                    int(b["start_f"]) != engine.clip_end_f(a) - \
                    int(tr["duration_f"]):
                dropped_transitions.append(tr.get("id"))
                continue
            kept.append(tr)
        p["transitions"] = kept
    return {"removed_clips": removed_clips, "shifted": shifted,
            "dropped_transitions": [x for x in dropped_transitions if x]}


def cut_by_transcript(p, delete_segments=None, delete_texts=None,
                      keep_ranges=None, pad=0.0, ripple=True):
    """删掉某几句字幕 = 剪掉对应口播区间并波纹拼接（一次撤销）。

    多个区间从后往前删（前面的帧坐标不被后面的删除影响）。
    magnetic 主轨磁吸在操作期间临时关闭、结束恢复原值，
    避免主轨自动闭合与全轨波纹双重移位；撤销一步全恢复。
    """
    plan = plan_cut_ranges(p, delete_segments, delete_texts,
                           keep_ranges, pad)
    total_before = engine.project_duration(p)
    removed, shifted, dropped = [], 0, []
    magnetic_was = p.get("magnetic")
    try:
        with _OneUndoStep(p):
            if "magnetic" in p:
                p["magnetic"] = False
            for start_f, end_f in reversed(plan["ranges_f"]):
                r = _cut_one_range(p, start_f, end_f, ripple=ripple)
                removed += r["removed_clips"]
                shifted += r["shifted"]
                dropped += r["dropped_transitions"]
            if "magnetic" in p:
                p["magnetic"] = magnetic_was
    except Exception:
        if "magnetic" in p:
            p["magnetic"] = magnetic_was
        raise
    return {"ranges": plan["ranges"], "picked": plan["picked"],
            "delete_seconds": plan["delete_seconds"],
            "removed_clips": removed, "shifted": shifted,
            "dropped_transitions": dropped, "ripple": bool(ripple),
            "duration_before_s": round(total_before, 3),
            "duration_after_s": round(engine.project_duration(p), 3),
            "subtitles": subtitle_segments(p)}


def segments_stats(segments):
    """v1.2.1: ASR segment coverage summary for the subtitle panel."""
    segs = list(segments or [])
    if not segs:
        return {"count": 0, "speech_s": 0.0, "span_s": 0.0, "coverage": 0.0}
    speech = sum(max(0.0, float(s.get("end", 0)) - float(s.get("start", 0)))
                 for s in segs)
    span = max(float(s.get("end", 0)) for s in segs) - \
        min(float(s.get("start", 0)) for s in segs)
    return {"count": len(segs), "speech_s": round(speech, 3),
            "span_s": round(span, 3),
            "coverage": round(speech / span, 3) if span > 0 else 0.0}
