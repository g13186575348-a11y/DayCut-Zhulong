"""DayCut·烛龙 智能媒体（v3.2.1）：智能抠像 / 人声分离 / TTS 配音。

全本地、不上传，自动接入模式与 asr.py / ai.py 一致：调用时自动探测
（环境变量 > 随包 bin/models > 数据目录 > PATH/系统已装），手动环境
变量配置不被自动探测覆盖（设了但路径不存在时中文报错、不悄悄改用
别的），未就绪给中文引导结构；download_* 才是显式下载，带断点续传、
大小与 sha256 校验、进度回调。模型与运行时都不塞安装包，按需下载
到数据目录 smart/ 下（与 asr 的 asr/ 并列）。

选型实测（2026-12-14 本 VM 1.5 CPU，速度只作量级，Windows 真机另测）：

1. 智能抠像 = MODNet 人像抠图 ONNX（Xenova/modnet，Apache-2.0）。
   fp32 模型 25.9MB、512x352 输入约 0.58s/帧（VM），发丝级 alpha；
   量化版 6.6MB 反而更慢（约 1.08s/帧）且边缘过渡带更宽，只作
   轻量备选。否掉：rembg（u2net/u2net_human_seg 模型各 176MB +
   一串依赖，通用显著性不如 MODNet 人像专用）、MediaPipe selfie
   segmentation（win wheel 33MB + opencv-contrib 依赖，mask 粗糙
   无发丝 alpha）、RobustVideoMatting（无官方 ONNX 权重分发，
   需自转换）。视频逐帧 MODNet 无时序一致性，长视频闪烁待真机
   评估，帧数/分辨率有护栏。
2. 人声分离 = UVR MDX-Net（UVR-MDX-NET-Voc_FT.onnx，66.8MB，
   TRvlvr/model_repo 公开模型仓）。STFT/ISTFT 与分块重叠淡化在本
   模块用 numpy 实现（n_fft=6144、hop=1024、dim_f=3072、dim_t=256、
   compensate=1.021，与 UVR 参数表一致）。合成混音实测（TTS 人声+
   和弦/底鼓/踩镲）：人声 SNR 由混音 -4.2dB 提到分离轨 20.3dB，
   伴奏轨对真伴奏 24.4dB；VM 约 15.5s/块（每块步进 4.44s 音频，
   约 3.5 倍实时耗时），Windows 真机 CPU 预计快数倍、待实测。
   否掉：demucs（torch win wheel 121MB + 模型，运行时过重）、
   spleeter（TensorFlow 依赖链）。MDX 模型权重许可：UVR 社区公开
   分发、无明确许可证文件，商用分发前需复核（挂账）。
3. TTS 配音 = Piper 官方预编译单程序（rhasspy/piper 2023.11.14-2，
   win zip 22.5MB / linux tar 26.5MB，含 espeak-ng 数据）+ 中文语音
   zh_CN-huayan-medium（63.2MB，22050Hz，piper-voices）。VM 合成
   7.0s 中文约 2.1s 推理（RTF 0.32）。否掉：edge-tts（在线服务、
   违反本地优先，只作备选说明不实现）、sherpa-onnx（中文语音模型
   另需选型，Piper 单 exe+单模型文件更贴随包模式）。Piper 本体
   MIT、内含 espeak-ng（GPLv3）与 onnxruntime（MIT），随包分发
   须附许可证（挂账）。多音字/数字读法由 espeak-ng 前端决定，
   不保证读对（如「行长」「2026年」），文案可改写拼音/汉字绕开。

运行时：抠像与分离共用 onnxruntime + numpy 两个官方 wheel
（cp312，与随包 embeddable CPython 3.12 对齐；win 两 wheel 合计
约 29MB 下载、linux 约 43MB），download_runtime() 下载校验后
解压到数据目录 smart/runtime 并插入 sys.path——embeddable Python
无 pip、._pth 限制 site-packages，这条旁置路线不改随包 Python。
系统已装 onnxruntime 时优先用系统的（开发机），手动环境变量
CANVASPR_SMART_RUNTIME 指向的目录优先于一切自动探测。
"""
import hashlib, json, math, os, re, shutil, struct, subprocess, sys
import tarfile, tempfile, threading, time, urllib.error, urllib.request, wave, zipfile
import zlib

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import engine  # noqa: E402  (same-dir sibling; CLI/server put app/ on path)

VERSION = "3.2.1"

# ---------------- 目录表（大小/sha256 均为 2026-12-14 实测下载核对） ----------------

# onnxruntime 1.32.0 + numpy 2.5.5 官方 wheel（PyPI files.pythonhosted.org，
# sha256 为 PyPI 发布 digest 且本地下载复核一致）。仅 cp312 x86_64：
# 与随包 embeddable CPython 3.12 对齐；其它 Python 版本请系统自装
# onnxruntime 或设 CANVASPR_SMART_RUNTIME（detect 会中文说明）。
RUNTIME_CATALOG = {
    "win-x64": [
        {"file": "onnxruntime-1.32.0-cp312-cp312-win_amd64.whl",
         "bytes": 16698767,
         "sha256": "efe7456952c243a05a53d5b8732953625144642c2f3989094277f6217f0c0c40",
         "url": "https://files.pythonhosted.org/packages/a9/3e/27039badc39a1b01628b6b40b1ff1bf4a886e6dfb2f311c483606b7c86f7/onnxruntime-1.32.0-cp312-cp312-win_amd64.whl",
         "label": "onnxruntime 1.32.0（推理引擎，约 16MB）"},
        {"file": "numpy-2.5.5-cp312-cp312-win_amd64.whl",
         "bytes": 12580189,
         "sha256": "919eb420662b0b4ba34889df503f3d5329775b0c1d5f7e5f5af4fba8315b1e30",
         "url": "https://files.pythonhosted.org/packages/d1/71/b1ce51834c21020d189332979d38ba7350eb6cd7ca8c8ec424a663b0ca6f/numpy-2.5.5-cp312-cp312-win_amd64.whl",
         "label": "numpy 2.5.5（数组计算，约 12MB）"},
    ],
    "linux-x64": [
        {"file": "onnxruntime-1.32.0-cp312-cp312-manylinux_2_28_x86_64.whl",
         "bytes": 27780211,
         "sha256": "99e1074c4b2197accd5073052a465361be17b89c093b8ffb6e6bd8f986c52df8",
         "url": "https://files.pythonhosted.org/packages/a3/81/55845186c20cba59f614991f4065dea148e48eeb9749893768c85ce64327/onnxruntime-1.32.0-cp312-cp312-manylinux_2_28_x86_64.whl",
         "label": "onnxruntime 1.32.0（推理引擎，约 26MB）"},
        {"file": "numpy-2.5.5-cp312-cp312-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl",
         "bytes": 15720599,
         "sha256": "704d819265e5d1064d932968e9ee85fff2103ccc78c05b878c06943ba27b8507",
         "url": "https://files.pythonhosted.org/packages/99/61/522b973ba38987b22a4a71beaed2ea6ac9fd4f687baaa2bc9a45100625e0/numpy-2.5.5-cp312-cp312-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl",
         "label": "numpy 2.5.5（数组计算，约 15MB）"},
    ],
}
RUNTIME_VERSIONS = {"onnxruntime": "1.32.0", "numpy": "2.5.5"}

# MODNet（Xenova/modnet，Apache-2.0；sha256 为 HF LFS oid 且本地复核一致）
CUTOUT_MODELS = {
    "modnet": {
        "file": "modnet.onnx", "bytes": 25888640,
        "sha256": "07c308cf0fc7e6e8b2065a12ed7fc07e1de8febb7dc7839d7b7f15dd66584df9",
        "url": "https://huggingface.co/Xenova/modnet/resolve/main/onnx/model.onnx",
        "label": "MODNet fp32（推荐：发丝级边缘，约 25MB）",
    },
    "modnet-quantized": {
        "file": "modnet-quantized.onnx", "bytes": 6632188,
        "sha256": "92e49898c3e05a6d7a944fc67a8cb87c4aad754ffb6ebd949528c7d1105fee3a",
        "url": "https://huggingface.co/Xenova/modnet/resolve/main/onnx/model_quantized.onnx",
        "label": "MODNet 量化版（约 6MB，边缘略软且实测更慢，只作轻量备选）",
    },
}
DEFAULT_CUTOUT_MODEL = "modnet"

# UVR MDX-Net 人声模型（TRvlvr/model_repo 公开仓；权重许可待复核，见模块头）
SEPARATE_MODEL = {
    "name": "mdx-voc-ft", "file": "UVR-MDX-NET-Voc_FT.onnx",
    "bytes": 66762490,
    "sha256": "534b2070fcc7df514b13ef660dc8cbb328679c2374d04354a5c42bb14ecce111",
    "url": ("https://github.com/TRvlvr/model_repo/releases/download/"
            "all_public_uvr_models/UVR-MDX-NET-Voc_FT.onnx"),
    "label": "MDX-Net 人声分离模型 Voc_FT（约 64MB）",
    # UVR 参数表：dim_f/dim_t 由模型输入形状 4x3072x256 实测钉死
    "sample_rate": 44100, "n_fft": 6144, "hop": 1024,
    "dim_f": 3072, "dim_t": 256, "compensate": 1.021,
}

# Piper 官方预编译（rhasspy/piper 2023.11.14-2；win zip 与 linux tar
# 均本地下载核 sha256。包内含 piper 主程序 + espeak-ng 数据 +
# onnxruntime 动态库，解压到 smart/bin/piper 即可用）
PIPER_BINARY_CATALOG = {
    "win-x64": {
        "file": "piper_windows_amd64.zip", "bytes": 22477236,
        "sha256": "f3c58906402b24f3a96d92145f58acba6d86c9b5db896d207f78dc80811efcea",
        "url": ("https://github.com/rhasspy/piper/releases/download/"
                "2023.11.14-2/piper_windows_amd64.zip"),
        "exe": "piper.exe",
    },
    "linux-x64": {
        "file": "piper_linux_x86_64.tar.gz", "bytes": 26460462,
        "sha256": "a50cb45f355b7af1f6d758c1b360717877ba0a398cc8cbe6d2a7a3a26e225992",
        "url": ("https://github.com/rhasspy/piper/releases/download/"
                "2023.11.14-2/piper_linux_x86_64.tar.gz"),
        "exe": "piper",
    },
}

# Piper 中文语音（rhasspy/piper-voices；onnx sha256 为 HF LFS oid 复核一致，
# .json 为同名配置文件，Piper 要求与 onnx 同目录同名）
TTS_VOICES = {
    "zh_CN-huayan-medium": {
        "file": "zh_CN-huayan-medium.onnx", "bytes": 63201294,
        "sha256": "9929917bf8cabb26fd528ea44d3a6699c11e87317a14765312420be230be0f3d",
        "url": ("https://huggingface.co/rhasspy/piper-voices/resolve/main/"
                "zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx"),
        "config_file": "zh_CN-huayan-medium.onnx.json",
        "config_bytes": 4822,
        "config_sha256": "d521dc45504a8ccc99e325822b35946dd701840bfb07e3dbb31a40929ed6a82b",
        "config_url": ("https://huggingface.co/rhasspy/piper-voices/resolve/main/"
                       "zh/zh_CN/huayan/medium/zh_CN-huayan-medium.onnx.json"),
        "sample_rate": 22050,
        "label": "中文女声 huayan（普通话，约 60MB）",
    },
}
DEFAULT_TTS_VOICE = "zh_CN-huayan-medium"

GUIDE = {
    "runtime_text": (
        "智能抠像与人声分离共用本地推理运行时（onnxruntime + numpy）。"
        "首次使用点「一键下载运行时」：Windows 约 29MB，下载校验后解压到"
        "数据目录 smart/runtime，之后完全在本机跑、不上传。开发机已装 "
        "onnxruntime 时自动用系统的；也可手动把解压好的运行时目录设到"
        "环境变量 CANVASPR_SMART_RUNTIME。注意运行时 wheel 只对 "
        "CPython 3.12 x86_64（与打包版随包 Python 一致），其它版本请"
        "自行 pip install onnxruntime numpy 后自动接入。"),
    "cutout_text": (
        "抠像模型还没下载。首次使用点「一键下载抠像模型」：MODNet 约 "
        "25MB，下载到数据目录 smart/models，带断点续传与 sha256 校验；"
        "下完自动接入。也可手动把 modnet.onnx 放进 smart/models，或设"
        "环境变量 CANVASPR_CUTOUT_MODEL 指向模型文件；国内网络下不动时"
        "可设 CANVASPR_SMART_HF_BASE 为镜像（如 https://hf-mirror.com）。"),
    "separate_text": (
        "人声分离模型还没下载。首次使用点「一键下载分离模型」：MDX-Net "
        "约 64MB，下载到数据目录 smart/models，带断点续传与 sha256 "
        "校验。也可手动把 UVR-MDX-NET-Voc_FT.onnx 放进 smart/models，"
        "或设环境变量 CANVASPR_SEPARATE_MODEL 指向模型文件。分离在本机 "
        "CPU 上跑，长音频较慢（先截取片段更快），音频不上传。"),
    "tts_text": (
        "本地配音需要 Piper 程序 + 中文语音模型。正常打包版会把 piper "
        "随包放在 bin 目录下；若缺失可一键下载官方预编译版（约 22MB）"
        "到数据目录 smart/bin。语音模型首次一键下载约 60MB 到 "
        "smart/models/tts，带断点续传与 sha256 校验，之后合成完全在"
        "本机。也可设环境变量 CANVASPR_PIPER_BIN / CANVASPR_TTS_VOICE "
        "指向手动放置的程序/语音文件；国内网络下不动时可设 "
        "CANVASPR_SMART_HF_BASE 为镜像（如 https://hf-mirror.com）。"),
    "privacy_text": "抠像、分离、配音全程在本机 CPU 上跑，素材不上传任何服务器。",
    "tts_reading_text": (
        "多音字与数字读法由语音前端决定，不保证读对（如「行长」"
        "「2026年」）；读错时把文案改写成同音字或汉字数字再合成。"),
}


class SmartError(ValueError):
    """智能媒体错误：中文可读（CLI/GUI 直接展示）。"""


# ---------------- 路径与探测（自动接入，同 asr.py 模式） ----------------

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


def smart_dir():
    return os.path.join(data_dir(), "smart")


def runtime_dir():
    return os.path.join(smart_dir(), "runtime")


def model_dir():
    return os.path.join(smart_dir(), "models")


def tts_model_dir():
    return os.path.join(model_dir(), "tts")


def binary_dir():
    return os.path.join(smart_dir(), "bin")


def _platform_key():
    import platform
    machine = platform.machine().lower()
    if os.name == "nt" and machine in ("amd64", "x86_64"):
        return "win-x64"
    if sys.platform.startswith("linux") and machine in ("x86_64", "amd64"):
        return "linux-x64"
    return None


def _bundled_roots():
    return [_HERE, os.path.dirname(_HERE),
            os.path.join(_HERE, "bin"),
            os.path.join(os.path.dirname(_HERE), "bin"),
            os.path.join(os.path.dirname(_HERE), "media-bin")]


def _resolve_env_path(value, names):
    """环境变量可指文件或目录（目录则在里面找目标文件）。"""
    if os.path.isfile(value):
        return value
    if os.path.isdir(value):
        for name in names:
            cand = os.path.join(value, name)
            if os.path.isfile(cand):
                return cand
    return None


def _find_file(env_var, names, extra_dirs, env_label):
    """返回 (path, source, env_error)。手动 env 不被自动探测覆盖。"""
    env = os.environ.get(env_var)
    if env:
        found = _resolve_env_path(env, names)
        if found:
            return found, "env", None
        return None, "env", (
            f"环境变量 {env_var} 指向的{env_label}不存在：{env}。"
            "手动配置不会被自动探测覆盖，请改对路径或删掉该环境变量"
            "后重试。")
    for root in _bundled_roots() + extra_dirs:
        for name in names:
            cand = os.path.join(root, name)
            if os.path.isfile(cand):
                src = "data" if root in extra_dirs else "bundled"
                return cand, src, None
    return None, None, None


def _find_cutout_model(name=DEFAULT_CUTOUT_MODEL):
    if name not in CUTOUT_MODELS:
        raise SmartError(f"未知抠像模型：{name}，可选："
                         + "、".join(CUTOUT_MODELS))
    meta = CUTOUT_MODELS[name]
    path, src, err = _find_file(
        "CANVASPR_CUTOUT_MODEL", [meta["file"]],
        [model_dir(), os.path.join(_HERE, "models"),
         os.path.join(os.path.dirname(_HERE), "models")], "抠像模型")
    if err or path:
        return path, src, err
    # 默认模型未装但备选已装时认备选（用户下过量化版不白下）
    if name == DEFAULT_CUTOUT_MODEL:
        for alt, ameta in CUTOUT_MODELS.items():
            if alt == name:
                continue
            cand = os.path.join(model_dir(), ameta["file"])
            if os.path.isfile(cand):
                return cand, "data", None
    return None, None, None


def _cutout_model_name_of(path):
    base = os.path.basename(path or "")
    for name, meta in CUTOUT_MODELS.items():
        if meta["file"] == base:
            return name
    return base or None


def _find_separate_model():
    return _find_file(
        "CANVASPR_SEPARATE_MODEL", [SEPARATE_MODEL["file"]],
        [model_dir(), os.path.join(_HERE, "models"),
         os.path.join(os.path.dirname(_HERE), "models")], "人声分离模型")


def _piper_exe_name():
    return "piper.exe" if os.name == "nt" else "piper"


def _find_piper():
    # 随包布局是 bin/piper/piper.exe（整目录含 espeak-ng-data），
    # _bundled_roots 只到 bin/ 一层，故名字表须带 piper/ 子路径，
    # 否则 CLI 直跑（不经 server 的 CANVASPR_PIPER_BIN 桥接）找不到。
    names = [_piper_exe_name(), "piper", "piper.exe",
             os.path.join("piper", _piper_exe_name()),
             os.path.join("piper", "piper"),
             os.path.join("piper", "piper.exe")]
    path, src, err = _find_file(
        "CANVASPR_PIPER_BIN", names,
        [os.path.join(binary_dir(), "piper"), binary_dir()], "配音程序 piper")
    if err or path:
        return path, src, err
    w = shutil.which("piper")
    if w:
        return w, "path", None
    return None, None, None


_piper_version_cache = {}


def _file_identity(path):
    try:
        st = os.stat(path)
        return (os.path.abspath(path), st.st_size, st.st_mtime_ns)
    except OSError:
        return (os.path.abspath(path), None, None)

def _piper_version(path):
    if not path:
        return None
    key = _file_identity(path)  # 同路径换了新 piper 必须重探
    if key in _piper_version_cache:
        return _piper_version_cache[key]
    ver = None
    try:
        env = dict(os.environ)
        if os.name != "nt":
            # linux 版动态库与主程序同目录，补 LD_LIBRARY_PATH 兜底
            env["LD_LIBRARY_PATH"] = os.path.dirname(
                os.path.abspath(path)) + os.pathsep + \
                env.get("LD_LIBRARY_PATH", "")
        r = subprocess.run([path, "--version"], capture_output=True,
                           text=True, timeout=5, env=env)
        text = ((r.stdout or "") + (r.stderr or "")).strip()
        if r.returncode == 0 and text:
            ver = text.splitlines()[0].strip()
    except Exception:
        ver = None
    if len(_piper_version_cache) > 32:
        _piper_version_cache.clear()
    _piper_version_cache[key] = ver
    return ver


def _find_tts_voice(voice=DEFAULT_TTS_VOICE):
    if voice not in TTS_VOICES:
        raise SmartError(f"未知配音语音：{voice}，可选："
                         + "、".join(TTS_VOICES))
    meta = TTS_VOICES[voice]
    return _find_file(
        "CANVASPR_TTS_VOICE", [meta["file"]],
        [tts_model_dir(), model_dir(),
         os.path.join(_HERE, "models", "tts"),
         os.path.join(os.path.dirname(_HERE), "models", "tts")],
        "配音语音模型")


# ---------------- 推理运行时（onnxruntime + numpy 旁置加载） ----------------

_NP = None
_ORT = None
_runtime_cache = None


def _runtime_env_error():
    env = os.environ.get("CANVASPR_SMART_RUNTIME")
    if env and not os.path.isdir(os.path.join(env, "onnxruntime")):
        return (f"环境变量 CANVASPR_SMART_RUNTIME 指向的运行时目录不对："
                f"{env}（里面应有 onnxruntime 子目录）。"
                "手动配置不会被自动探测覆盖，请改对路径或删掉该环境"
                "变量后重试。")
    return None


def _import_runtime():
    """导入 numpy+onnxruntime（缓存）。返回状态 dict，不抛错。

    顺序：手动 env 目录 > 系统已装 > 数据目录旁置运行时。系统已装
    时不往 sys.path 塞旁置目录，避免 numpy 版本被悄悄换掉影响同
    进程其它模块。"""
    global _NP, _ORT, _runtime_cache
    if _NP is not None and _ORT is not None:
        return _runtime_cache
    env = os.environ.get("CANVASPR_SMART_RUNTIME")
    err = _runtime_env_error()
    status = {"ok": False, "state": "no_runtime", "source": None,
              "numpy_version": None, "onnxruntime_version": None,
              "runtime_dir": runtime_dir(), "message": ""}
    if err:
        status.update(state="env_invalid", source="env", message=err)
        return status
    source = None
    if env:
        if env not in sys.path:
            sys.path.insert(0, env)
        source = "env"
    else:
        import importlib.util
        if importlib.util.find_spec("onnxruntime") is not None:
            source = "system"
        elif os.path.isdir(os.path.join(runtime_dir(), "onnxruntime")):
            if runtime_dir() not in sys.path:
                sys.path.insert(0, runtime_dir())
            source = "data"
    if source is None:
        status["message"] = "未检测到本地推理运行时（onnxruntime + numpy）"
        return status
    try:
        import numpy as np
        import onnxruntime as ort
    except Exception as e:
        status.update(
            state="runtime_broken", source=source,
            message=(f"推理运行时无法加载（来源 {source}）：{e}。"
                     "多半是运行时与当前 Python 版本不匹配（旁置运行时"
                     "只对 CPython 3.12 x86_64），或文件损坏；可删掉"
                     f" {runtime_dir()} 后重新一键下载，或自行 pip "
                     "install onnxruntime numpy。"))
        return status
    _NP, _ORT = np, ort
    status.update(ok=True, state="ready", source=source,
                  numpy_version=getattr(np, "__version__", None),
                  onnxruntime_version=getattr(ort, "__version__", None),
                  message=(f"推理运行时已就绪：onnxruntime "
                           f"{getattr(ort, '__version__', '')} + numpy "
                           f"{getattr(np, '__version__', '')}（{source}）"))
    _runtime_cache = status
    return status


def _require_runtime():
    st = _import_runtime()
    if not st["ok"]:
        raise SmartError(st["message"] + "。" + GUIDE["runtime_text"])
    return _NP, _ORT


_ORT_SESSION_LOCK = threading.Lock()

def _ort_session(model_path):
    _np, ort = _require_runtime()
    cache = getattr(_ort_session, "_cache", None)
    if cache is None:
        cache = _ort_session._cache = {}
    # Key by file identity: a re-downloaded model at the same path
    # must not keep serving the old (possibly corrupt) session.
    key = _file_identity(model_path)
    if key not in cache:
        with _ORT_SESSION_LOCK:
            if key not in cache:
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = max(1, min(8, os.cpu_count() or 4))
                opts.log_severity_level = 3
                try:
                    cache[key] = ort.InferenceSession(
                        model_path, sess_options=opts,
                        providers=["CPUExecutionProvider"])
                except Exception as e:
                    raise SmartError(
                        f"模型加载失败：{model_path}（{e}）。"
                        "文件可能损坏或与运行时不匹配，请删掉后重新一键下载。")
                while len(cache) > 2:  # bound: each session pins model RAM
                    cache.pop(next(iter(cache)))
    return cache[key]


# ---------------- detect（三能力状态 + 引导） ----------------

def _catalog_entry(meta, dest):
    size = os.path.getsize(dest) if os.path.isfile(dest) else None
    part = dest + ".part"
    partial = os.path.getsize(part) if os.path.isfile(part) else 0
    return {"file": meta["file"], "bytes": meta["bytes"],
            "size_mb": round(meta["bytes"] / 1048576, 1),
            "sha256": meta["sha256"], "label": meta["label"],
            "url": _hf_url(meta["url"]), "dest": dest,
            "installed": size == meta["bytes"],
            "size_mismatch": size is not None and size != meta["bytes"],
            "partial_bytes": partial,
            "resumable": 0 < partial < meta["bytes"],
            "download_pct": round(100.0 * partial / meta["bytes"], 1)
            if partial else (100.0 if size == meta["bytes"] else 0.0)}


def _known_size_mismatch(path, metas):
    """True only when path is a known catalog file with the wrong
    size (truncated download). User-supplied custom models with a
    different name/size are left alone."""
    base = os.path.basename(path or "")
    for meta in metas:
        if meta["file"] == base:
            return os.path.isfile(path) and \
                os.path.getsize(path) != meta["bytes"]
    return False

def detect(probe_runtime=True):
    """探测三项智能能力可用性（自动接入入口，GUI 启动/CLI status 用）。

    每项能力 state: ready / no_runtime / no_model / no_binary /
    no_ffmpeg / env_invalid / runtime_broken；未就绪带中文 guide 与
    要下载的大小/落点（ensure 结构），不静默大下载。
    """
    ffmpeg = engine.ffmpeg_path()
    if probe_runtime:
        runtime = _import_runtime()
    else:
        runtime = {"ok": None, "state": "not_probed", "source": None,
                   "numpy_version": None, "onnxruntime_version": None,
                   "runtime_dir": runtime_dir(),
                   "message": "未探测运行时（probe_runtime=False）"}
    runtime_dl_bytes = sum(
        w["bytes"] for w in RUNTIME_CATALOG.get(_platform_key() or "", []))

    def cap_base():
        return {"ok": False, "state": "no_model", "message": "",
                "guide": None, "action_text": ""}

    # --- 抠像 ---
    cut = cap_base()
    cmodel, csrc, cerr = _find_cutout_model()
    cut.update(model=cmodel, model_name=_cutout_model_name_of(cmodel),
               model_source=csrc,
               catalog={name: _catalog_entry(
                   meta, os.path.join(model_dir(), meta["file"]))
                   for name, meta in CUTOUT_MODELS.items()},
               default_model=DEFAULT_CUTOUT_MODEL)
    if cerr:
        cut.update(state="env_invalid", message=cerr, guide=GUIDE)
    elif not runtime["ok"] and probe_runtime:
        cut.update(state=runtime["state"], message=runtime["message"],
                   guide=GUIDE,
                   action_text=(f"先一键下载推理运行时（约 "
                                f"{round(runtime_dl_bytes / 1048576)}MB）"
                                if runtime_dl_bytes else
                                "先按引导装好 onnxruntime + numpy"))
    elif cmodel and _known_size_mismatch(cmodel, CUTOUT_MODELS.values()):
        cut.update(state="model_corrupt",
                   message="抠像模型文件大小不对（下载可能中断或已损坏）",
                   guide=GUIDE,
                   action_text="重新一键下载抠像模型（校验后自动接入）")
    elif not cmodel:
        cut.update(message="抠像模型还没下载", guide=GUIDE,
                   action_text="点「一键下载抠像模型」（约 25MB，断点续传、"
                               "校验后自动接入）")
    elif not ffmpeg:
        cut.update(state="no_ffmpeg",
                   message="缺少 ffmpeg，无法解码图片/视频。" + engine.TOOL_GUIDE,
                   guide=GUIDE)
    else:
        cut.update(ok=True, state="ready",
                   message=f"智能抠像已就绪：{cut['model_name']}（本机抠像，不上传）",
                   action_text="可直接抠像")

    # --- 人声分离 ---
    sep = cap_base()
    smodel, ssrc, serr = _find_separate_model()
    sep.update(model=smodel, model_name=SEPARATE_MODEL["name"],
               model_source=ssrc,
               catalog=_catalog_entry(
                   SEPARATE_MODEL,
                   os.path.join(model_dir(), SEPARATE_MODEL["file"])))
    if serr:
        sep.update(state="env_invalid", message=serr, guide=GUIDE)
    elif not runtime["ok"] and probe_runtime:
        sep.update(state=runtime["state"], message=runtime["message"],
                   guide=GUIDE,
                   action_text=(f"先一键下载推理运行时（约 "
                                f"{round(runtime_dl_bytes / 1048576)}MB）"
                                if runtime_dl_bytes else
                                "先按引导装好 onnxruntime + numpy"))
    elif smodel and _known_size_mismatch(smodel, [SEPARATE_MODEL]):
        sep.update(state="model_corrupt",
                   message="人声分离模型文件大小不对（下载可能中断或已损坏）",
                   guide=GUIDE,
                   action_text="重新一键下载分离模型（校验后自动接入）")
    elif not smodel:
        sep.update(message="人声分离模型还没下载", guide=GUIDE,
                   action_text="点「一键下载分离模型」（约 64MB，断点续传、"
                               "校验后自动接入）")
    elif not ffmpeg:
        sep.update(state="no_ffmpeg",
                   message="缺少 ffmpeg，无法抽取音频。" + engine.TOOL_GUIDE,
                   guide=GUIDE)
    else:
        sep.update(ok=True, state="ready",
                   message="人声分离已就绪：MDX-Net Voc_FT（本机分离，不上传）",
                   action_text="可直接分离")

    # --- TTS 配音 ---
    tts_cap = cap_base()
    piper, psrc, perr = _find_piper()
    voice_path, vsrc, verr = _find_tts_voice()
    vmeta = TTS_VOICES[DEFAULT_TTS_VOICE]
    voice_cfg = (os.path.splitext(voice_path)[0] + ".onnx.json"
                 if voice_path else None)
    tts_cap.update(binary=piper, binary_source=psrc,
                   voice=voice_path, voice_name=DEFAULT_TTS_VOICE,
                   voice_source=vsrc, voice_config=voice_cfg,
                   sample_rate=vmeta["sample_rate"],
                   catalog={name: _catalog_entry(
                       meta, os.path.join(tts_model_dir(), meta["file"]))
                       for name, meta in TTS_VOICES.items()},
                   default_voice=DEFAULT_TTS_VOICE)
    piper_version = _piper_version(piper) if piper else None
    tts_cap["binary_version"] = piper_version
    if perr or verr:
        tts_cap.update(state="env_invalid", message=perr or verr,
                       guide=GUIDE)
    elif piper and piper_version is None:
        tts_cap.update(
            state="binary_broken",
            message=(f"配音程序无法运行：{piper}（--version 无响应）。"
                     "多半是缺同目录动态库（onnxruntime/espeak-ng 等），"
                     "请删掉该目录重新一键下载配音程序。"),
            guide=GUIDE,
            action_text="重新一键下载配音程序（补齐动态库）")
    elif not piper:
        tts_cap.update(state="no_binary",
                       message="未检测到本地配音程序 piper", guide=GUIDE,
                       action_text="点「一键下载配音程序」（约 22MB）或用"
                                   "打包版随包 bin/piper")
    elif not voice_path:
        tts_cap.update(message="配音程序已就绪，但中文语音模型还没下载",
                       guide=GUIDE,
                       action_text="点「一键下载语音模型」（约 60MB，断点"
                                   "续传、校验后自动接入）")
    elif not os.path.isfile(voice_cfg):
        tts_cap.update(state="no_model",
                       message=(f"语音模型缺配置文件：{voice_cfg}。"
                                "Piper 要求 .onnx.json 与模型同目录，"
                                "请重新一键下载语音模型。"),
                       guide=GUIDE,
                       action_text="重新一键下载语音模型（补齐配置文件）")
    else:
        tts_cap.update(ok=True, state="ready",
                       message=(f"本地配音已就绪：Piper + "
                                f"{DEFAULT_TTS_VOICE}（本机合成，不上传）"),
                       action_text="可直接配音")

    caps = {"cutout": cut, "separate": sep, "tts": tts_cap}
    return {
        "ok": all(c["ok"] for c in caps.values()),
        "any_ready": any(c["ok"] for c in caps.values()),
        "capabilities": caps,
        "runtime": runtime,
        "runtime_download_bytes": runtime_dl_bytes or None,
        "data_dir": data_dir(), "smart_dir": smart_dir(),
        "model_dir": model_dir(), "binary_dir": binary_dir(),
        "ffmpeg": ffmpeg, "guide": GUIDE,
        "message": "；".join(c["message"] for c in caps.values()),
    }


def _require_capability(name):
    st = detect()
    cap = st["capabilities"][name]
    if not cap["ok"]:
        guide_key = {"cutout": "cutout_text", "separate": "separate_text",
                     "tts": "tts_text"}[name]
        extra = GUIDE["runtime_text"] if cap["state"] in (
            "no_runtime", "runtime_broken") else GUIDE[guide_key]
        raise SmartError(cap["message"] + "。" + extra)
    return st, cap


# ---------------- 显式下载（断点续传 + sha256 校验 + 进度回调） ----------------

def _hf_url(url):
    base = os.environ.get("CANVASPR_SMART_HF_BASE")
    if base and not base.lower().startswith(("https://", "http://")):
        raise SmartError(
            f"下载镜像地址不对：{base}。CANVASPR_SMART_HF_BASE "
            "须为 http:// 或 https:// 地址（file:// 等不接受）。")
    if base and url.startswith("https://huggingface.co/"):
        return base.rstrip("/") + url[len("https://huggingface.co"):]
    return url

def _check_disk_space(dest_dir, needed_bytes, label):
    try:
        os.makedirs(dest_dir, exist_ok=True)
        free = shutil.disk_usage(dest_dir).free
    except OSError:
        return
    if free < needed_bytes:
        raise SmartError(
            f"磁盘空间不足：{label}需约 {needed_bytes // 1048576}MB，"
            f"{dest_dir} 所在盘只剩约 {free // 1048576}MB，"
            "请清理空间后重试。")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _download_file(url, dest, expected_bytes, expected_sha256,
                   progress_cb=None, timeout=60, label="文件"):
    """下载到 dest：.part 断点续传（Range），大小+sha256 校验后
    原子改名。已存在且校验通过则直接返回（不重复下载）。同 asr 模式。"""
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
    if progress_cb:
        have0 = os.path.getsize(part) if os.path.isfile(part) else 0
        progress_cb({"label": label, "downloaded": have0,
                     "total": expected_bytes,
                     "pct": round(100.0 * have0 / expected_bytes, 1)
                     if expected_bytes else None})
    have = os.path.getsize(part) if os.path.isfile(part) else 0
    if have > expected_bytes:
        os.remove(part)
        have = 0
    headers = {"User-Agent": "DayCut-Smart/3.2.1"}
    if have:
        headers["Range"] = f"bytes={have}-"
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 416 and have == expected_bytes:
            resp = None  # 已下完，只差校验改名
        else:
            raise SmartError(
                f"{label}下载失败（HTTP {e.code}）：{url}。"
                "请检查网络，或设 CANVASPR_SMART_HF_BASE 为镜像地址"
                "后重试（已下载部分保留，可断点续传）。")
    except (urllib.error.URLError, OSError) as e:
        raise SmartError(
            f"{label}下载失败（网络不通）：{url}（{e}）。"
            "请检查网络，或设 CANVASPR_SMART_HF_BASE 为镜像地址"
            "后重试（已下载部分保留，可断点续传）。")
    if resp is not None:
        with resp:
            if have and getattr(resp, "status", 200) == 200:
                have = 0  # 服务器忽略 Range 返回全量：从头写
            elif have:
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
                            raise SmartError(
                                f"{label}下载数据超过预期大小"
                                f"（{expected_bytes} 字节），已中止。"
                                "镜像可能不对，请换回官方地址。")
                        f.write(chunk)
                        done += len(chunk)
                        if progress_cb and \
                                time.time() - last_report >= 0.25:
                            last_report = time.time()
                            progress_cb({
                                "label": label, "downloaded": done,
                                "total": expected_bytes,
                                "pct": round(100.0 * done /
                                             expected_bytes, 1)
                                if expected_bytes else None})
                    f.flush(); os.fsync(f.fileno())
            except SmartError:
                raise
            except OSError as e:
                raise SmartError(
                    f"{label}下载中断（{e}），已保留 {done} 字节，"
                    "重新点下载可断点续传。")
    size = os.path.getsize(part) if os.path.isfile(part) else 0
    if size != expected_bytes:
        raise SmartError(
            f"{label}下载不完整：应为 {expected_bytes} 字节，实际 "
            f"{size} 字节。已保留部分文件，重新点下载可断点续传。")
    digest = _sha256_file(part)
    if digest != expected_sha256:
        os.remove(part)
        raise SmartError(
            f"{label}校验失败（sha256 不符），已删除坏文件请重新下载。"
            "若反复失败，可能是镜像文件不对，请换回官方地址。")
    os.replace(part, dest)
    if progress_cb:
        progress_cb({"label": label, "downloaded": expected_bytes,
                     "total": expected_bytes, "pct": 100.0})
    return {"path": dest, "bytes": expected_bytes,
            "sha256": expected_sha256, "cached": False}


def _safe_extract_zip(zf, dest_dir, strip_prefix=None):
    """解压 zip 并防路径穿越（zip slip）；返回解出的相对路径列表。"""
    out = []
    dest_abs = os.path.abspath(dest_dir)
    infos = zf.infolist()
    if len(infos) > 20000:
        raise SmartError("压缩包文件数过多，已拒绝解压（疑似异常包）")
    total_uncompressed = sum(max(0, i.file_size) for i in infos)
    if total_uncompressed > 2 * 1024 * 1024 * 1024:
        raise SmartError("压缩包解压后过大（超过 2GB），已拒绝解压")
    for info in infos:
        # Unix symlink entries in a zip must not be materialised.
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise SmartError(
                f"压缩包内含符号链接，已拒绝解压：{info.filename}")
        name = info.filename.replace("\\", "/")
        if strip_prefix and name.startswith(strip_prefix):
            name = name[len(strip_prefix):]
        if not name or name.endswith("/"):
            continue
        target = os.path.abspath(os.path.join(dest_abs, name))
        if not target.startswith(dest_abs + os.sep):
            raise SmartError(f"压缩包内含非法路径，已拒绝解压：{info.filename}")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with zf.open(info) as src, open(target, "wb") as dst:
            shutil.copyfileobj(src, dst)
        out.append(name)
    return out


def download_runtime(progress_cb=None, timeout=60):
    """显式下载 onnxruntime+numpy 官方 wheel 并解压到 smart/runtime。

    仅 CPython 3.12 x86_64（win/linux）；其它环境请系统自装后自动
    接入。已就绪（系统或旁置）时直接返回，不重复下载。"""
    st = _import_runtime()
    if st["ok"]:
        return {"runtime": st, "cached": True, "status": detect()}
    if st["state"] == "env_invalid":
        raise SmartError(st["message"])
    key = _platform_key()
    if key is None or sys.version_info[:2] != (3, 12):
        raise SmartError(
            "当前平台/ Python 版本没有可一键下载的推理运行时"
            f"（仅 Windows/Linux x64 + CPython 3.12，当前 "
            f"{sys.platform} / Python {sys.version_info[0]}."
            f"{sys.version_info[1]}）。请自行 pip install "
            "onnxruntime numpy，装好后自动接入；或用打包版随包 "
            "Python（3.12）运行。")
    wheel_dir = os.path.join(smart_dir(), "wheels")
    results = []
    for meta in RUNTIME_CATALOG[key]:
        dest = os.path.join(wheel_dir, meta["file"])
        results.append(_download_file(
            meta["url"], dest, meta["bytes"], meta["sha256"],
            progress_cb, timeout, label=meta["label"]))
    dest_dir = runtime_dir()
    os.makedirs(dest_dir, exist_ok=True)
    extracted = 0
    for meta in RUNTIME_CATALOG[key]:
        with zipfile.ZipFile(os.path.join(wheel_dir, meta["file"])) as zf:
            extracted += len(_safe_extract_zip(zf, dest_dir))
    marker = {"versions": RUNTIME_VERSIONS, "platform": key,
              "python": "3.12", "extracted_files": extracted}
    with open(os.path.join(dest_dir, ".daycut-runtime.json"), "w",
              encoding="utf-8") as f:
        json.dump(marker, f, ensure_ascii=False, indent=2)
    return {"runtime": _import_runtime(), "cached": False,
            "wheels": results, "extracted_files": extracted,
            "status": detect()}


def download_cutout_model(name=DEFAULT_CUTOUT_MODEL, progress_cb=None,
                          timeout=60):
    """显式下载 MODNet 抠像模型到 smart/models。"""
    if name not in CUTOUT_MODELS:
        raise SmartError(f"未知抠像模型：{name}，可选："
                         + "、".join(CUTOUT_MODELS))
    meta = CUTOUT_MODELS[name]
    dest = os.path.join(model_dir(), meta["file"])
    r = _download_file(_hf_url(meta["url"]), dest, meta["bytes"],
                       meta["sha256"], progress_cb, timeout,
                       label=f"抠像模型 {name}")
    return {"model": name, **r, "status": detect()}


def download_separate_model(progress_cb=None, timeout=60):
    """显式下载 MDX-Net 人声分离模型到 smart/models。"""
    meta = SEPARATE_MODEL
    dest = os.path.join(model_dir(), meta["file"])
    r = _download_file(meta["url"], dest, meta["bytes"], meta["sha256"],
                       progress_cb, timeout, label="人声分离模型")
    return {"model": meta["name"], **r, "status": detect()}


def download_tts_voice(voice=DEFAULT_TTS_VOICE, progress_cb=None,
                       timeout=60):
    """显式下载 Piper 中文语音（onnx + 同名 .onnx.json）到 smart/models/tts。"""
    if voice not in TTS_VOICES:
        raise SmartError(f"未知配音语音：{voice}，可选："
                         + "、".join(TTS_VOICES))
    meta = TTS_VOICES[voice]
    r = _download_file(_hf_url(meta["url"]),
                       os.path.join(tts_model_dir(), meta["file"]),
                       meta["bytes"], meta["sha256"], progress_cb,
                       timeout, label=f"配音语音 {voice}")
    cfg = _download_file(_hf_url(meta["config_url"]),
                         os.path.join(tts_model_dir(), meta["config_file"]),
                         meta["config_bytes"], meta["config_sha256"],
                         progress_cb, timeout, label="配音语音配置")
    return {"voice": voice, **r, "config": cfg, "status": detect()}


def download_piper(progress_cb=None, timeout=60):
    """显式下载 Piper 官方预编译程序到 smart/bin/piper。

    打包版应随包 bin/piper（见回报打包方案）；此为缺失时的一键补齐。
    macOS 无官方预编译包，请随包或自行编译后设 CANVASPR_PIPER_BIN。"""
    key = _platform_key()
    if key is None:
        raise SmartError(
            "当前平台没有 Piper 官方预编译包可一键下载"
            "（仅 Windows x64 / Linux x64）。请用打包版随包的 piper，"
            "或自行编译后设环境变量 CANVASPR_PIPER_BIN 指向它。")
    meta = PIPER_BINARY_CATALOG[key]
    dest_dir = os.path.join(binary_dir(), "piper")
    os.makedirs(dest_dir, exist_ok=True)
    archive = os.path.join(binary_dir(), meta["file"])
    r = _download_file(meta["url"], archive, meta["bytes"],
                       meta["sha256"], progress_cb, timeout,
                       label="配音程序 Piper")
    if key == "win-x64":
        with zipfile.ZipFile(archive) as zf:
            extracted = _safe_extract_zip(zf, dest_dir,
                                          strip_prefix="piper/")
    else:
        extracted = []
        dest_abs = os.path.abspath(dest_dir)
        with tarfile.open(archive, "r:gz") as tf:
            for member in tf.getmembers():
                name = member.name.replace("\\", "/")
                if name.startswith("piper/"):
                    name = name[len("piper/"):]
                if not name or name.endswith("/"):
                    continue
                target = os.path.abspath(os.path.join(dest_abs, name))
                if not target.startswith(dest_abs + os.sep):
                    raise SmartError(
                        f"压缩包内含非法路径，已拒绝解压：{member.name}")
                os.makedirs(os.path.dirname(target), exist_ok=True)
                if member.issym() or member.islnk():
                    # libespeak-ng.so.1 -> .so.1.52.0.1 这类符号链接
                    # 必须还原，否则动态链接器找不到库（实测 127）
                    link = os.path.basename(member.linkname)
                    if os.path.lexists(target):
                        os.remove(target)
                    os.symlink(link, target)
                    extracted.append(name)
                elif member.isfile():
                    src = tf.extractfile(member)
                    with open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted.append(name)
    os.remove(archive)
    exe = os.path.join(dest_dir, meta["exe"])
    if os.path.isfile(exe) and os.name != "nt":
        os.chmod(exe, 0o755)
    if meta["exe"] not in extracted:
        raise SmartError("配音程序包里没找到 piper 主程序，"
                         "请重新下载或改用打包版随包程序。")
    _piper_version_cache.clear()
    return {"platform": key, "binary": exe,
            "extracted_files": len(extracted), "cached": r["cached"],
            "status": detect()}


def download(what="all", progress_cb=None, timeout=60,
             cutout_model=DEFAULT_CUTOUT_MODEL):
    """一键下载入口：what = all/runtime/cutout/separate/tts/piper。

    all = 运行时 + 抠像模型 + 分离模型 + 配音程序 + 中文语音
    （Windows 合计约 29+25+64+22+60 = 200MB，逐项断点续传校验；
    已就绪的项跳过）。"""
    if what not in ("all", "runtime", "cutout", "separate", "tts",
                    "piper"):
        raise SmartError(f"未知下载项：{what}，可选 "
                         "all/runtime/cutout/separate/tts/piper")
    out = {}
    if what in ("all", "runtime"):
        out["runtime"] = download_runtime(progress_cb, timeout)
    if what in ("all", "cutout"):
        out["cutout"] = download_cutout_model(cutout_model, progress_cb,
                                              timeout)
    if what in ("all", "separate"):
        out["separate"] = download_separate_model(progress_cb, timeout)
    if what in ("all", "piper"):
        out["piper"] = download_piper(progress_cb, timeout)
    if what in ("all", "tts"):
        out["tts"] = download_tts_voice(progress_cb=progress_cb,
                                        timeout=timeout)
    out["status"] = detect()
    return out


# ---------------- 通用小工具（纯函数，单测直喂） ----------------

def _finite(value, name):
    if isinstance(value, bool) or value is None:
        raise SmartError(f"{name}非法：{value!r}（须为有限数字）")
    try:
        f = float(value)
    except (TypeError, ValueError):
        raise SmartError(f"{name}非法：{value!r}（须为有限数字）")
    if not math.isfinite(f):
        raise SmartError(f"{name}非法：{value!r}（不能是 NaN/无穷）")
    return f


def cutout_input_size(width, height, max_side=512):
    """MODNet 推理输入尺寸：长边压到 max_side、双边取 32 倍数。

    纯函数。MODNet 官方参考实现以 512 为参考边长、尺寸须为 32
    倍数（编码器下采样对齐）；小图不放大（长边 < max_side 时按
    原尺寸取 32 倍数，至少 32）。"""
    w, h = int(width), int(height)
    if w <= 0 or h <= 0:
        raise SmartError(f"图片尺寸非法：{width}x{height}")
    ms = int(_finite(max_side, "推理边长 max_side"))
    if ms < 64 or ms > 2048:
        raise SmartError(f"推理边长 max_side 须在 64~2048 之间（收到 {ms}）")
    scale = min(1.0, ms / max(w, h))
    rw = max(32, int(round(w * scale / 32)) * 32)
    rh = max(32, int(round(h * scale / 32)) * 32)
    return rw, rh


def resize_bilinear(np, arr, out_w, out_h):
    """numpy 双线性缩放（align_corners=False），arr 为 [H,W] 或 [H,W,C]。

    纯函数（np 显式传入便于单测）。返回 float32。"""
    arr = np.asarray(arr, dtype=np.float32)
    in_h, in_w = arr.shape[0], arr.shape[1]
    if (in_w, in_h) == (out_w, out_h):
        return arr.copy()
    xs = (np.arange(out_w, dtype=np.float32) + 0.5) * (in_w / out_w) - 0.5
    ys = (np.arange(out_h, dtype=np.float32) + 0.5) * (in_h / out_h) - 0.5
    xs = np.clip(xs, 0, in_w - 1)
    ys = np.clip(ys, 0, in_h - 1)
    x0 = np.floor(xs).astype(np.int64)
    y0 = np.floor(ys).astype(np.int64)
    x1 = np.minimum(x0 + 1, in_w - 1)
    y1 = np.minimum(y0 + 1, in_h - 1)
    wx = (xs - x0).astype(np.float32)
    wy = (ys - y0).astype(np.float32)
    if arr.ndim == 3:
        wx = wx[None, :, None]
        wy = wy[:, None, None]
    else:
        wx = wx[None, :]
        wy = wy[:, None]
    top = arr[np.ix_(y0, x0)] * (1 - wx) + arr[np.ix_(y0, x1)] * wx \
        if arr.ndim == 2 else \
        arr[y0][:, x0] * (1 - wx) + arr[y0][:, x1] * wx
    bot = arr[np.ix_(y1, x0)] * (1 - wx) + arr[np.ix_(y1, x1)] * wx \
        if arr.ndim == 2 else \
        arr[y1][:, x0] * (1 - wx) + arr[y1][:, x1] * wx
    return (top * (1 - wy) + bot * wy).astype(np.float32)


def write_png_rgba(path, np, rgba):
    """纯标准库写 RGBA PNG（zlib + struct），不依赖 PIL/ffmpeg 编码。

    rgba: uint8 [H,W,4]。逐行 filter=0，压缩级别 6。"""
    rgba = np.ascontiguousarray(rgba, dtype=np.uint8)
    h, w = rgba.shape[0], rgba.shape[1]
    raw = np.zeros((h, 1 + w * 4), dtype=np.uint8)
    raw[:, 1:] = rgba.reshape(h, w * 4)
    comp = zlib.compress(raw.tobytes(), 6)

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", comp)
           + chunk(b"IEND", b""))
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(png)
    os.replace(tmp, path)
    return len(png)


def _ffmpeg_decode_raw(media_path, width, height, pix_fmt="rgb24",
                       frames=1, vf=None, timeout=300):
    """ffmpeg 解码为 rawvideo 字节（图片 1 帧 / 音频另走）。"""
    ffmpeg = engine.require_ffmpeg()
    cmd = [ffmpeg, "-y", "-v", "error", "-i", media_path]
    if vf:
        cmd += ["-vf", vf]
    if frames:
        cmd += ["-frames:v", str(frames)]
    cmd += ["-f", "rawvideo", "-pix_fmt", pix_fmt, "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SmartError("解码素材超时，已中止。素材可能过大或损坏，"
                         "请换一张图/截取一段再试。")
    except OSError as e:
        raise SmartError(f"无法启动 ffmpeg 解码素材：{e}")
    expect = width * height * (3 if pix_fmt == "rgb24" else 4) * (frames or 1)
    if r.returncode != 0 or len(r.stdout) < expect:
        reason, key = engine.translate_ffmpeg_error(
            r.stderr.decode("utf-8", "replace"), "解码素材")
        raise SmartError(f"解码素材失败：{reason}。请确认文件是图片/视频"
                         "且未损坏。" + (f"关键信息：{key}" if key else ""))
    return r.stdout[:expect]


# ---------------- 智能抠像（MODNet） ----------------

MAX_IMAGE_PIXELS = 60_000_000
DEFAULT_VIDEO_MAX_FRAMES = 900       # 30fps 约 30 秒；逐帧推理很慢，先护栏
DEFAULT_VIDEO_MAX_SIDE = 1920


def _matte_for_rgb(np, session, rgb_uint8, max_side=512):
    """RGB uint8 [H,W,3] -> alpha float32 [H,W]（0~1，原尺寸）。"""
    h, w = rgb_uint8.shape[0], rgb_uint8.shape[1]
    rw, rh = cutout_input_size(w, h, max_side)
    small = resize_bilinear(np, rgb_uint8, rw, rh)
    x = (small / 255.0 - 0.5) / 0.5            # MODNet 归一化 mean/std=0.5
    x = np.ascontiguousarray(x.transpose(2, 0, 1)[None], dtype=np.float32)
    inp_name = session.get_inputs()[0].name
    try:
        out = session.run(None, {inp_name: x})[0]
    except Exception as e:
        raise SmartError(f"抠像推理失败：{e}。模型可能损坏，请删掉后"
                         "重新一键下载抠像模型。")
    matte = np.clip(out[0, 0].astype(np.float32), 0.0, 1.0)
    if matte.shape != (h, w):
        matte = np.clip(resize_bilinear(np, matte, w, h), 0.0, 1.0)
    return matte


def _alpha_stats(np, matte):
    return {
        "foreground_ratio": round(float((matte > 0.5).mean()), 4),
        "edge_ratio": round(float(((matte > 0.05) & (matte < 0.95)).mean()), 4),
        "alpha_mean": round(float(matte.mean()), 4),
    }


def cutout_image(in_path, out_png=None, model=DEFAULT_CUTOUT_MODEL,
                 max_side=512, progress_cb=None):
    """人像抠像：图片 -> 带 alpha 通道的 PNG（背景透明）。

    max_side 为推理参考边长（512 为 MODNet 官方参考；调大边缘更细
    但更慢）。原图带透明时按 ffmpeg 解码的 RGB 处理（透明区颜色
    不可考）。返回尺寸/alpha 统计/耗时。"""
    if not in_path or not os.path.isfile(in_path):
        raise SmartError(f"要抠像的图片不存在：{in_path}")
    if out_png is None:
        base, _ext = os.path.splitext(os.path.abspath(in_path))
        out_png = base + "_cutout.png"
    if os.path.splitext(out_png)[1].lower() != ".png":
        raise SmartError(f"抠像图片输出须为 .png（带 alpha 通道）：{out_png}")
    if os.path.abspath(out_png) == os.path.abspath(in_path):
        raise SmartError("输出路径与原图相同，拒绝覆盖原图，请换个文件名。")
    _st, cap = _require_capability("cutout")
    np, _ort = _require_runtime()
    model_path, _src, _err = _find_cutout_model(model)
    if not model_path:
        raise SmartError("抠像模型还没下载。" + GUIDE["cutout_text"])
    try:
        info = engine.probe_media(in_path)
    except Exception as e:
        raise SmartError(f"无法识别图片：{in_path}（{e}）")
    w, h = int(info.get("width") or 0), int(info.get("height") or 0)
    if w <= 0 or h <= 0:
        raise SmartError(f"图片尺寸读不到：{in_path}，请确认是图片文件。")
    if w * h > MAX_IMAGE_PIXELS:
        raise SmartError(
            f"图片过大（{w}x{h}，超过 {MAX_IMAGE_PIXELS // 1000000} 百万"
            "像素护栏），请先缩小图片再抠像。")
    t0 = time.time()
    if progress_cb:
        progress_cb({"stage": "decode", "pct": None})
    raw = _ffmpeg_decode_raw(in_path, w, h)
    rgb = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 3).copy()
    if progress_cb:
        progress_cb({"stage": "matte", "pct": None})
    session = _ort_session(model_path)
    matte = _matte_for_rgb(np, session, rgb, max_side)
    rgba = np.dstack([rgb, (matte * 255.0 + 0.5).astype(np.uint8)])
    nbytes = write_png_rgba(out_png, np, rgba)
    return {"output": os.path.abspath(out_png), "bytes": nbytes,
            "width": w, "height": h, "model": _cutout_model_name_of(model_path),
            "model_path": model_path, **_alpha_stats(np, matte),
            "elapsed_s": round(time.time() - t0, 2)}


def _video_out_format(out_path):
    ext = os.path.splitext(out_path or "")[1].lower()
    if ext == ".webm":
        return "webm"
    if ext == ".mov":
        return "mov"
    raise SmartError(
        f"抠像视频输出须为 .webm 或 .mov（带 alpha 通道）：{out_path}。"
        "MP4 不支持透明通道，剪辑里叠加请用 WebM（VP9 alpha）或 "
        "MOV（ProRes 4444 alpha）。")


def _encoder_available(name):
    cache = getattr(_encoder_available, "_cache", None)
    if cache is None:
        cache = _encoder_available._cache = {}
    if name not in cache:
        ffmpeg = engine.ffmpeg_path()
        ok = False
        if ffmpeg:
            try:
                r = subprocess.run([ffmpeg, "-hide_banner", "-encoders"],
                                   capture_output=True, text=True,
                                   timeout=15)
                ok = re.search(rf"^\s*\S+\s+{re.escape(name)}\s",
                               r.stdout or "", re.M) is not None
            except Exception:
                ok = False
        cache[name] = ok
    return cache[name]


def cutout_video(in_path, out_path=None, model=DEFAULT_CUTOUT_MODEL,
                 max_side=512, max_frames=DEFAULT_VIDEO_MAX_FRAMES,
                 out_max_side=DEFAULT_VIDEO_MAX_SIDE, fps=None,
                 progress_cb=None, timeout=None):
    """人像抠像视频：逐帧 MODNet -> 带 alpha 的 WebM/MOV。

    护栏：帧数超过 max_frames（默认 900，约 30 秒@30fps）中文拒绝，
    先截取片段或调大 max_frames；输出长边超过 out_max_side（默认
    1920）等比缩小（偶数尺寸）。fps 可降帧率（如 15）省一半时间。
    原声保留（WebM 转 Opus / MOV 转 AAC）。逐帧推理无时序一致性，
    边缘可能轻微闪烁；VM 上约 0.6s/帧（512 边长），真机另测。"""
    if not in_path or not os.path.isfile(in_path):
        raise SmartError(f"要抠像的视频不存在：{in_path}")
    if out_path is None:
        base, _ext = os.path.splitext(os.path.abspath(in_path))
        out_path = base + "_cutout.webm"
    fmt = _video_out_format(out_path)
    if os.path.abspath(out_path) == os.path.abspath(in_path):
        raise SmartError("输出路径与原视频相同，拒绝覆盖原视频。")
    max_frames = int(_finite(max_frames, "最大帧数 max_frames"))
    if max_frames < 1 or max_frames > 100000:
        raise SmartError(f"max_frames 须在 1~100000 之间（收到 {max_frames}）")
    out_max_side = int(_finite(out_max_side, "输出边长上限 out_max_side"))
    if out_max_side < 64 or out_max_side > 7680:
        raise SmartError(f"out_max_side 须在 64~7680 之间（收到 {out_max_side}）")
    if fps is not None:
        fps = _finite(fps, "输出帧率 fps")
        if fps <= 0 or fps > 120:
            raise SmartError(f"fps 须在 0~120 之间（收到 {fps}）")
    _st, _cap = _require_capability("cutout")
    np, _ort = _require_runtime()
    model_path, _src, _err = _find_cutout_model(model)
    if not model_path:
        raise SmartError("抠像模型还没下载。" + GUIDE["cutout_text"])
    try:
        info = engine.probe_media(in_path)
    except Exception as e:
        raise SmartError(f"无法识别视频：{in_path}（{e}）")
    if not info.get("has_video") or info.get("kind") == "image":
        raise SmartError(f"素材不是视频，无法逐帧抠像：{in_path}。"
                         "图片请用 cutout_image。")
    w, h = int(info["width"]), int(info["height"])
    src_fps = float(info.get("fps") or 0) or 30.0
    dur = float(info.get("video_duration") or info.get("duration") or 0)
    out_fps = float(fps) if fps else src_fps
    est_frames = int(math.ceil(dur * out_fps)) if dur else None
    if est_frames and est_frames > max_frames:
        raise SmartError(
            f"视频太长：约 {est_frames} 帧（{dur:.1f} 秒 @ {out_fps:g}fps）"
            f"超过护栏 {max_frames} 帧。逐帧抠像很慢，请先截取片段、"
            "降低 fps，或调大 max_frames 后重试。")
    scale = min(1.0, out_max_side / max(w, h))
    ow = max(2, int(w * scale) // 2 * 2)
    oh = max(2, int(h * scale) // 2 * 2)
    ffmpeg = engine.require_ffmpeg()
    session = _ort_session(model_path)
    # 解码管线：缩放+降帧在 ffmpeg 侧做，逐帧读 rgb24
    vf = f"scale={ow}:{oh}"
    if fps:
        vf += f",fps={out_fps:g}"
    dec_cmd = [ffmpeg, "-v", "error", "-i", in_path, "-vf", vf,
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    if fmt == "webm":
        venc = ["-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p",
                "-b:v", "0", "-crf", "18", "-auto-alt-ref", "0",
                "-deadline", "realtime", "-cpu-used", "5"]
        aenc = ["-c:a", "libopus", "-b:a", "128k"]
        codec_name = "vp9-alpha"
    elif _encoder_available("prores_ks"):
        venc = ["-c:v", "prores_ks", "-profile:v", "4444",
                "-pix_fmt", "yuva444p10le"]
        aenc = ["-c:a", "aac", "-b:a", "192k"]
        codec_name = "prores4444-alpha"
    else:
        venc = ["-c:v", "qtrle", "-pix_fmt", "argb"]
        aenc = ["-c:a", "aac", "-b:a", "192k"]
        codec_name = "qtrle-alpha"
    has_audio = bool(info.get("has_audio"))
    enc_cmd = [ffmpeg, "-y", "-v", "error",
               "-f", "rawvideo", "-pix_fmt", "rgba",
               "-s", f"{ow}x{oh}", "-r", f"{out_fps:g}", "-i", "-",
               "-i", in_path, "-map", "0:v"]
    if has_audio:
        enc_cmd += ["-map", "1:a:0"]
    enc_cmd += venc + (aenc if has_audio else []) + [out_path]
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    frame_bytes = ow * oh * 3
    t0 = time.time()
    deadline = t0 + timeout if timeout else None
    dec = enc = None
    frames_done = 0
    stats_acc = []
    success = False
    try:
        dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
        enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE,
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE)
        while True:
            if deadline and time.time() > deadline:
                raise SmartError(
                    f"视频抠像超时（超过 {timeout:.0f} 秒）已中止，"
                    f"已处理 {frames_done} 帧。请截取更短片段或降低 fps。")
            raw = dec.stdout.read(frame_bytes)
            if not raw or len(raw) < frame_bytes:
                break
            if frames_done >= max_frames:
                raise SmartError(
                    f"帧数超过护栏 {max_frames} 帧已中止（视频实际帧数"
                    "比探测值多）。请截取片段或调大 max_frames。")
            rgb = np.frombuffer(raw, dtype=np.uint8).reshape(oh, ow, 3).copy()
            matte = _matte_for_rgb(np, session, rgb, max_side)
            rgba = np.dstack([rgb, (matte * 255.0 + 0.5).astype(np.uint8)])
            try:
                enc.stdin.write(rgba.tobytes())
            except (BrokenPipeError, OSError):
                break
            frames_done += 1
            if frames_done % 30 == 1:
                stats_acc.append(_alpha_stats(np, matte))
            if progress_cb and (frames_done % 10 == 0 or
                                frames_done == est_frames):
                progress_cb({"stage": "cutout_video",
                             "frames_done": frames_done,
                             "frames_total": est_frames,
                             "pct": round(100.0 * frames_done / est_frames, 1)
                             if est_frames else None})
        success = True   # 逐帧处理完；编码失败在下方检查时再删
    finally:
        for proc, close_in in ((dec, False), (enc, True)):
            if proc is None:
                continue
            try:
                if close_in and proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
        if dec is not None:
            try:
                dec.wait(timeout=10)
            except Exception:
                dec.kill()
        enc_err = b""
        if enc is not None:
            try:
                enc_err = enc.stderr.read() if enc.stderr else b""
                enc.wait(timeout=120)
            except Exception:
                enc.kill()
        if not success and os.path.isfile(out_path):
            try:
                os.remove(out_path)   # 失败不留半成品冒充成品
            except OSError:
                pass
    if frames_done == 0:
        raise SmartError(f"视频没有解出任何帧：{in_path}，请确认文件未损坏。")
    if enc is None or enc.returncode != 0 or \
            not os.path.isfile(out_path) or os.path.getsize(out_path) == 0:
        if os.path.isfile(out_path):
            try:
                os.remove(out_path)
            except OSError:
                pass
        reason, key = engine.translate_ffmpeg_error(
            enc_err.decode("utf-8", "replace"), "编码抠像视频")
        raise SmartError(f"编码抠像视频失败：{reason}。"
                         + (f"关键信息：{key}" if key else ""))
    avg_fg = (round(sum(s["foreground_ratio"] for s in stats_acc)
                    / len(stats_acc), 4) if stats_acc else None)
    return {"output": os.path.abspath(out_path),
            "bytes": os.path.getsize(out_path),
            "width": ow, "height": oh, "fps": out_fps,
            "frames": frames_done, "codec": codec_name,
            "has_audio": has_audio,
            "scaled": (ow, oh) != (w, h),
            "model": _cutout_model_name_of(model_path),
            "foreground_ratio_avg": avg_fg,
            "elapsed_s": round(time.time() - t0, 2),
            "note": ("逐帧抠像无时序一致性，边缘可能轻微闪烁。"
                     + ("WebM 的 VP9 alpha 存在附加块里：浏览器与 "
                        "libvpx-vp9 解码器能读，ffmpeg 原生 vp9 解码器"
                        "会忽略 alpha（叠加变黑底）；要在剪辑里直接"
                        "叠加请输出 .mov（ProRes 4444 alpha 原生可读，"
                        "文件较大）。"
                        if fmt == "webm" else
                        "MOV 为 ProRes 4444 alpha，ffmpeg 原生解码可读，"
                        "文件较大。"))}


# ---------------- 人声分离（MDX-Net，numpy STFT/ISTFT） ----------------

MDX_CHUNK = SEPARATE_MODEL["hop"] * (SEPARATE_MODEL["dim_t"] - 1)  # 261120
DEFAULT_SEPARATE_MAX_SECONDS = 1200    # 20 分钟护栏（整段载入内存处理）


def mdx_chunk_starts(total_samples, overlap=0.25):
    """分块起点（纯函数）：块长 MDX_CHUNK、步进按 overlap 比例。

    音频短于一块时单块（调用方零填充到块长）；末块贴齐结尾，
    保证每样本至少被一块覆盖。"""
    overlap = _finite(overlap, "重叠比例 overlap")
    if overlap < 0 or overlap >= 0.75:
        raise SmartError(f"overlap 须在 0~0.75 之间（收到 {overlap}），"
                         "默认 0.25")
    n = int(total_samples)
    if n <= 0:
        raise SmartError("音频为空，无法分离。")
    if n <= MDX_CHUNK:
        return [0]
    step = max(1, int(MDX_CHUNK * (1.0 - overlap)))
    starts = list(range(0, n - MDX_CHUNK + 1, step))
    if starts[-1] + MDX_CHUNK < n:
        starts.append(n - MDX_CHUNK)
    return starts


def _hann_window(np, n_fft):
    # 周期 Hann（与 torch/librosa 默认一致，ISTFT 包络归一化可逆）
    return (0.5 - 0.5 * np.cos(
        2.0 * np.pi * np.arange(n_fft) / n_fft)).astype(np.float32)


def stft(np, x, n_fft, hop):
    """x [2,N] float32 -> [2, n_fft//2+1, T] complex（center 反射填充）。"""
    win = _hann_window(np, n_fft)
    xp = np.pad(x, ((0, 0), (n_fft // 2, n_fft // 2)), mode="reflect")
    n_frames = 1 + (xp.shape[1] - n_fft) // hop
    frames = np.lib.stride_tricks.as_strided(
        xp, shape=(x.shape[0], n_frames, n_fft),
        strides=(xp.strides[0], hop * xp.strides[1], xp.strides[1]))
    return np.fft.rfft(frames * win, axis=2).transpose(0, 2, 1)


def istft(np, spec, n_fft, hop, length):
    """stft 的逆：[2,F,T] complex -> [2,length] float32（包络归一化）。"""
    win = _hann_window(np, n_fft)
    frames = np.fft.irfft(spec.transpose(0, 2, 1), n=n_fft, axis=2)
    frames = (frames * win).astype(np.float32)
    n_frames = frames.shape[1]
    total = (n_frames - 1) * hop + n_fft
    out = np.zeros((spec.shape[0], total), dtype=np.float32)
    env = np.zeros(total, dtype=np.float32)
    win_sq = (win.astype(np.float64) ** 2).astype(np.float32)
    for i in range(n_frames):
        out[:, i * hop:i * hop + n_fft] += frames[:, i]
        env[i * hop:i * hop + n_fft] += win_sq
    env[env < 1e-10] = 1.0
    out /= env
    return out[:, n_fft // 2:n_fft // 2 + length]


def _write_wav_int16(path, np, x, sample_rate):
    """[2,N] float -> 16bit PCM wav（标准库 wave，分块转换防大拷贝）。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    peak = float(np.abs(x).max()) if x.size else 0.0
    with wave.open(tmp, "wb") as wf:
        wf.setnchannels(x.shape[0])
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        block = sample_rate * 5
        for s in range(0, x.shape[1], block):
            seg = np.clip(x[:, s:s + block], -1.0, 1.0)
            wf.writeframes(
                (seg.T * 32767.0).astype("<i2").tobytes())
    os.replace(tmp, path)
    return peak


def _rms_db(np, x):
    rms = float(np.sqrt((x.astype(np.float64) ** 2).mean())) if x.size else 0.0
    return round(20.0 * math.log10(rms), 2) if rms > 0 else None


def separate_vocals(media_path, out_dir=None, overlap=0.25,
                    max_seconds=DEFAULT_SEPARATE_MAX_SECONDS,
                    progress_cb=None, timeout=None):
    """人声分离：媒体 -> {vocals, accompaniment} 两轨 wav（44100 立体声）。

    MDX-Net 逐块推理（块 5.92s、默认 25% 重叠余弦淡化拼接），
    伴奏 = 混音 - 人声（保证两轨相加还原混音）。整段载入内存，
    max_seconds 默认 1200 护栏。返回两轨路径/RMS 读数/耗时。"""
    if not media_path or not os.path.isfile(media_path):
        raise SmartError(f"要分离的媒体文件不存在：{media_path}")
    max_seconds = _finite(max_seconds, "最大时长 max_seconds")
    if max_seconds < 1 or max_seconds > 7200:
        raise SmartError(f"max_seconds 须在 1~7200 之间（收到 {max_seconds}）")
    starts_check = mdx_chunk_starts(MDX_CHUNK, overlap)  # 先校验 overlap
    del starts_check
    _st, _cap = _require_capability("separate")
    np, _ort = _require_runtime()
    model_path, _src, _err = _find_separate_model()
    if not model_path:
        raise SmartError("人声分离模型还没下载。" + GUIDE["separate_text"])
    try:
        info = engine.probe_media(media_path)
    except Exception as e:
        raise SmartError(f"无法识别媒体：{media_path}（{e}）")
    if not info.get("has_audio"):
        raise SmartError(f"素材没有音轨，无法分离人声：{media_path}。"
                         "请换带声音的视频/音频素材。")
    dur = float(info.get("audio_duration") or info.get("duration") or 0)
    if dur > max_seconds:
        raise SmartError(
            f"音频太长（{dur:.0f} 秒，超过护栏 {max_seconds:.0f} 秒）。"
            "分离整段载入内存且 CPU 较慢，请先截取片段，或调大 "
            "max_seconds 后重试。")
    sr = SEPARATE_MODEL["sample_rate"]
    ffmpeg = engine.require_ffmpeg()
    t0 = time.time()
    if progress_cb:
        progress_cb({"stage": "decode", "pct": None})
    cmd = [ffmpeg, "-v", "error", "-i", media_path, "-vn",
           "-ac", "2", "-ar", str(sr), "-f", "f32le", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True,
                           timeout=min(600.0, timeout or 600.0))
    except subprocess.TimeoutExpired:
        raise SmartError("抽取音频超时，已中止。素材可能过大或损坏，"
                         "请先截取一段再分离。")
    except OSError as e:
        raise SmartError(f"无法启动 ffmpeg 抽取音频：{e}")
    if r.returncode != 0 or len(r.stdout) < sr * 2 * 4 // 10:
        reason, key = engine.translate_ffmpeg_error(
            r.stderr.decode("utf-8", "replace"), "抽取音频")
        raise SmartError(f"抽取音频失败：{reason}。请确认素材带音轨且"
                         "文件未损坏。" + (f"关键信息：{key}" if key else ""))
    mix = np.frombuffer(r.stdout, dtype=np.float32)
    mix = mix[:len(mix) // 2 * 2].reshape(-1, 2).T.copy()   # [2,N]
    n = mix.shape[1]
    if n / sr > max_seconds:
        raise SmartError(
            f"音频太长（{n / sr:.0f} 秒，超过护栏 {max_seconds:.0f} 秒），"
            "请先截取片段再分离。")
    session = _ort_session(model_path)
    inp_name = session.get_inputs()[0].name
    n_fft, hop = SEPARATE_MODEL["n_fft"], SEPARATE_MODEL["hop"]
    dim_f, dim_t = SEPARATE_MODEL["dim_f"], SEPARATE_MODEL["dim_t"]
    starts = mdx_chunk_starts(n, overlap)
    overlap_samples = int(MDX_CHUNK * float(overlap))
    fade = np.ones(MDX_CHUNK, dtype=np.float32)
    if overlap_samples > 0:
        ramp = (0.5 - 0.5 * np.cos(
            np.linspace(0, np.pi, overlap_samples))).astype(np.float32)
        fade[:overlap_samples] *= ramp
        fade[-overlap_samples:] *= ramp[::-1]
    voc = np.zeros((2, n), dtype=np.float32)
    wsum = np.zeros(n, dtype=np.float32)
    deadline = t0 + timeout if timeout else None
    for idx, s in enumerate(starts):
        if deadline and time.time() > deadline:
            raise SmartError(
                f"人声分离超时（超过 {timeout:.0f} 秒）已中止，"
                f"已处理 {idx}/{len(starts)} 块。请截取更短片段或调大超时。")
        chunk = mix[:, s:s + MDX_CHUNK]
        if chunk.shape[1] < MDX_CHUNK:      # 短音频末块零填充
            chunk = np.pad(chunk, ((0, 0), (0, MDX_CHUNK - chunk.shape[1])))
        spec = stft(np, chunk, n_fft, hop)[:, :dim_f, :]
        if spec.shape != (2, dim_f, dim_t):
            raise SmartError(
                f"分离频谱形状不对：{spec.shape}（应为 (2,{dim_f},{dim_t})），"
                "请确认模型文件完整后重试。")
        inp = np.stack([spec[0].real, spec[0].imag,
                        spec[1].real, spec[1].imag]).astype(np.float32)[None]
        try:
            out = session.run(None, {inp_name: inp})[0][0]
        except Exception as e:
            raise SmartError(f"人声分离推理失败：{e}。模型可能损坏，"
                             "请删掉后重新一键下载分离模型。")
        vspec = np.stack([out[0] + 1j * out[1], out[2] + 1j * out[3]])
        vspec = np.pad(vspec, ((0, 0), (0, 1), (0, 0)))   # 顶频 bin 补零
        v = istft(np, vspec, n_fft, hop, MDX_CHUNK) \
            * SEPARATE_MODEL["compensate"]
        seg_len = min(MDX_CHUNK, n - s)
        w = fade.copy()
        if idx == 0:
            w[:overlap_samples] = 1.0
        if idx == len(starts) - 1:
            w[-overlap_samples:] = 1.0
        voc[:, s:s + seg_len] += v[:, :seg_len] * w[:seg_len]
        wsum[s:s + seg_len] += w[:seg_len]
        if progress_cb:
            progress_cb({"stage": "separate", "chunks_done": idx + 1,
                         "chunks_total": len(starts),
                         "pct": round(100.0 * (idx + 1) / len(starts), 1)})
    voc = voc / np.maximum(wsum, 1e-6)
    acc = mix - voc
    if out_dir is None:
        out_dir = os.path.dirname(os.path.abspath(media_path))
    base = os.path.splitext(os.path.basename(media_path))[0]
    voc_path = os.path.join(out_dir, base + "_vocals.wav")
    acc_path = os.path.join(out_dir, base + "_accompaniment.wav")
    if os.path.abspath(voc_path) == os.path.abspath(media_path) or \
            os.path.abspath(acc_path) == os.path.abspath(media_path):
        raise SmartError("输出路径与原媒体相同，拒绝覆盖，请换输出目录。")
    voc_peak = _write_wav_int16(voc_path, np, voc, sr)
    acc_peak = _write_wav_int16(acc_path, np, acc, sr)
    return {"vocals": os.path.abspath(voc_path),
            "accompaniment": os.path.abspath(acc_path),
            "sample_rate": sr, "channels": 2,
            "duration_s": round(n / sr, 3), "chunks": len(starts),
            "overlap": float(overlap),
            "mix_rms_db": _rms_db(np, mix),
            "vocals_rms_db": _rms_db(np, voc),
            "accompaniment_rms_db": _rms_db(np, acc),
            "vocals_peak": round(voc_peak, 4),
            "accompaniment_peak": round(acc_peak, 4),
            "model": SEPARATE_MODEL["name"], "model_path": model_path,
            "elapsed_s": round(time.time() - t0, 2)}


# ---------------- TTS 配音（Piper） ----------------

MAX_TTS_CHARS = 2000


def validate_tts_text(text):
    """配音文案校验（纯函数）：非空、长度护栏、控制字符清理。"""
    if not isinstance(text, str):
        raise SmartError(f"配音文案须为字符串，收到 {type(text).__name__}")
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text).strip()
    if not cleaned:
        raise SmartError("配音文案不能为空，请填要朗读的文字。")
    if len(cleaned) > MAX_TTS_CHARS:
        raise SmartError(
            f"配音文案太长（{len(cleaned)} 字，超过 {MAX_TTS_CHARS} 字护栏），"
            "请分段合成。")
    return cleaned


def wav_info(path):
    """回读 wav 头：采样率/声道/时长（纯标准库，单测可喂合成 wav）。"""
    try:
        with wave.open(path, "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            if rate <= 0 or wf.getnchannels() <= 0:
                raise SmartError(f"配音结果 wav 头异常：{path}")
            return {"sample_rate": rate, "channels": wf.getnchannels(),
                    "sample_width": wf.getsampwidth(), "frames": frames,
                    "duration_s": round(frames / rate, 3) if rate else 0}
    except (wave.Error, EOFError, OSError) as e:
        raise SmartError(f"配音结果不是合法 wav：{path}（{e}）")


def tts(text, out_wav=None, voice=DEFAULT_TTS_VOICE, speed=1.0,
        progress_cb=None, timeout=None):
    """本地配音：中文文案 -> wav（Piper + huayan，22050Hz 单声道）。

    speed 为语速倍率（0.5~2.0，>1 更快；内部换算 Piper length-scale）。
    多音字/数字读法不保证读对，见 GUIDE['tts_reading_text']。
    返回输出路径与回读的时长/采样率。"""
    cleaned = validate_tts_text(text)
    speed = _finite(speed, "语速 speed")
    if speed < 0.5 or speed > 2.0:
        raise SmartError(f"speed 须在 0.5~2.0 之间（收到 {speed}），"
                         "1.0 为正常语速")
    if out_wav is None:
        out_wav = os.path.join(os.getcwd(), "daycut_tts.wav")
    if os.path.splitext(out_wav)[1].lower() != ".wav":
        raise SmartError(f"配音输出须为 .wav：{out_wav}")
    _st, _cap = _require_capability("tts")
    piper, _ps, _pe = _find_piper()
    voice_path, _vs, _ve = _find_tts_voice(voice)
    if not piper:
        raise SmartError("未检测到本地配音程序 piper。" + GUIDE["tts_text"])
    if not voice_path:
        raise SmartError("中文语音模型还没下载。" + GUIDE["tts_text"])
    os.makedirs(os.path.dirname(os.path.abspath(out_wav)), exist_ok=True)
    # Synthesise to a temp sibling and replace on success: a failed
    # run must not destroy a previous good wav at the same path.
    tmp_wav = os.path.abspath(out_wav) + f".tmp{os.getpid()}.wav"
    if timeout is None:
        timeout = max(60.0, len(cleaned) * 1.5)
    cmd = [piper, "--model", voice_path, "--output_file", tmp_wav,
           "--length-scale", f"{1.0 / speed:.4f}"]
    t0 = time.time()
    if progress_cb:
        progress_cb({"stage": "tts", "pct": None, "chars": len(cleaned)})
    env = dict(os.environ)
    if os.name != "nt":
        env["LD_LIBRARY_PATH"] = os.path.dirname(
            os.path.abspath(piper)) + os.pathsep + \
            env.get("LD_LIBRARY_PATH", "")
    try:
        r = subprocess.run(cmd, input=cleaned + "\n", capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        try: os.remove(tmp_wav)
        except OSError: pass
        raise SmartError(f"配音合成超时（超过 {timeout:.0f} 秒）已中止，"
                         "请缩短文案分段合成。")
    except OSError as e:
        try: os.remove(tmp_wav)
        except OSError: pass
        raise SmartError(
            f"无法启动配音程序 {piper}：{e}。Windows 上多半是缺同目录 "
            "dll（onnxruntime.dll/espeak-ng.dll 等），请补齐或重新"
            "一键下载配音程序。")
    if r.returncode != 0 or not os.path.isfile(tmp_wav) or \
            os.path.getsize(tmp_wav) <= 44:
        if os.path.isfile(tmp_wav):
            try:
                os.remove(tmp_wav)
            except OSError:
                pass
        detail = (r.stderr or "").strip().splitlines()
        raise SmartError(
            f"配音合成失败（Piper 退出码 {r.returncode}）。"
            "请确认语音模型与配置文件完整（可重新一键下载）。"
            + (f"关键信息：{detail[-1][:300]}" if detail else ""))
    try:
        info = wav_info(tmp_wav)
    except Exception:
        try: os.remove(tmp_wav)
        except OSError: pass
        raise
    os.replace(tmp_wav, out_wav)
    return {"output": os.path.abspath(out_wav),
            "bytes": os.path.getsize(out_wav),
            "text_chars": len(cleaned), "voice": voice,
            "voice_path": voice_path, "binary": piper, "speed": speed,
            **info, "elapsed_s": round(time.time() - t0, 2),
            "note": GUIDE["tts_reading_text"]}
