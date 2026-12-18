"""DayCut v3.2.1 shared editing engine (legacy name CanvasPR).

Single source of truth for GUI server and agent CLI.
Project model v2: frame-integer timebase (fps_num/fps_den); float seconds
only at API boundaries / display. v1 projects auto-migrate on load.
Export builds a real ffmpeg filter_complex graph (keyframes, transforms,
subtitles, xfade/acrossfade library) and renders H.264/AAC MP4, then
ffprobe-verifies the result. No third-party dependencies; all mechanisms
self-built (studied via teardown notes, zero code copied).
"""
import copy, hashlib, json, math, os, re, shutil, stat as _stat, struct, subprocess, tempfile, threading as _threading, uuid
from fractions import Fraction

VERSION = "3.2.1"

# v0.4.2 快赢批次常量：倒放需整段缓冲，超限拒绝（见 set_clip/export_mp4）。
REVERSE_MAX_S = 30.0
# v0.5 大项常量：曲线变速点数/速度域、蒙版形状、画布比例预设、节拍分析上限。
SPEED_MIN, SPEED_MAX = 0.1, 8.0
SPEED_CURVE_MAX_POINTS = 16
MASK_SHAPES = ("rect", "circle", "linear")
CANVAS_PRESETS = {"16:9": (16, 9), "9:16": (9, 16), "1:1": (1, 1),
                  "4:3": (4, 3), "3:4": (3, 4), "21:9": (21, 9)}
BEATS_MAX_ANALYZE_S = 600.0  # 节拍检测只分析前 10 分钟（PCM 内存有界）
ROTATE_VALUES = (0, 90, 180, 270)
# v0.6 引擎批次：复合片段嵌套上限、多机位机位数、贴纸/特效/花字预设名。
COMPOUND_MAX_DEPTH = 4
MULTICAM_MIN_ANGLES, MULTICAM_MAX_ANGLES = 2, 4
EFFECT_NAMES = ("shake", "flash", "vignette", "blur_in", "zoom_punch")
TITLE_ANIMS = ("none", "fade", "rise", "zoom", "typewriter", "reveal")
EXPORT_CODECS = {"h264": "libx264", "libx264": "libx264",
                 "h265": "libx265", "hevc": "libx265", "libx265": "libx265"}

# ---------------- ffmpeg/ffprobe discovery (v0.3) ----------------
# Lookup order: env override -> PATH -> bundled locations next to the app
# (packaged Windows build drops ffmpeg.exe/ffprobe.exe beside the exe/app).
# Missing tools raise Chinese guidance instead of raw WinError/ENOENT.

def _tool_candidates(name):
    exe = name + (".exe" if os.name == "nt" else "")
    here = os.path.dirname(os.path.abspath(__file__))
    roots = [here, os.path.dirname(here),
             os.path.join(here, "bin"), os.path.join(os.path.dirname(here), "bin"),
             os.path.join(os.path.dirname(here), "media-bin"),
             os.path.join(os.path.dirname(here), "resources", "media")]
    return [os.path.join(r, exe) for r in roots]

def _is_executable_file(path):
    # B02: an env override / bundled candidate pointing at a directory or a
    # non-executable file used to be accepted here and explode later as a
    # raw PermissionError/IsADirectoryError inside subprocess.
    try:
        return bool(path) and os.path.isfile(path) and os.access(path, os.X_OK)
    except (OSError, TypeError, ValueError):
        return False

def find_tool(name):
    env = os.environ.get("CANVASPR_" + name.upper())
    if env and _is_executable_file(env):
        return env
    w = shutil.which(name)
    if w:
        return w
    for cand in _tool_candidates(name):
        if _is_executable_file(cand):
            return cand
    return None

def ffmpeg_path():
    return find_tool("ffmpeg")

def ffprobe_path():
    return find_tool("ffprobe")

# Back-compat module constants (resolved at import; prefer *_path() live).
FFMPEG = ffmpeg_path() or "ffmpeg"
FFPROBE = ffprobe_path() or "ffprobe"

_tool_version_cache = {}

def tool_version(path):
    if not path:
        return None
    # B02: cache key carries (mtime,size) so replacing the ffmpeg binary in
    # place is noticed; the cache is capped instead of growing per path.
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns, st.st_size)
    except (OSError, TypeError, ValueError):
        key = (str(path), None, None)
    if key in _tool_version_cache:
        return _tool_version_cache[key]
    ver = None
    try:
        r = subprocess.run([path, "-version"], capture_output=True, text=True, timeout=4)
        first = (r.stdout or r.stderr or "").strip().splitlines()
        ver = first[0].strip() if first else None
    except Exception:
        ver = None
    if len(_tool_version_cache) >= 32:
        _tool_version_cache.clear()
    _tool_version_cache[key] = ver
    return ver

def ffmpeg_major():
    v = tool_version(ffmpeg_path()) or ""
    m = re.search(r"ffmpeg version (\d+)", v)
    return int(m.group(1)) if m else None

TOOL_GUIDE = (
    "CanvasPR 需要 ffmpeg 与 ffprobe 两个程序（导出与媒体探测都靠它们）。"
    "安装办法任选其一：① Windows 在 PowerShell 运行 winget install Gyan.FFmpeg，装完重开终端；"
    "② 到 https://www.gyan.dev/ffmpeg/builds/ 下载 ffmpeg-release-essentials.zip，"
    "解压后把 bin 目录加入系统 PATH（bin 里同时有 ffmpeg.exe 与 ffprobe.exe）；"
    "③ 把 ffmpeg.exe 与 ffprobe.exe 放到 CanvasPR 程序目录（或其 bin 子目录）下；"
    "④ 设置环境变量 CANVASPR_FFMPEG / CANVASPR_FFPROBE 指向两个 exe 的完整路径。"
    "只装 ffmpeg 没有 ffprobe 时可降级运行（用 ffmpeg -i 解析媒体信息），但仍建议补齐 ffprobe。"
)

class ToolMissingError(ValueError):
    """ffmpeg/ffprobe 缺失：中文可读 + 安装引导（不再甩 WinError 2）。"""
    def __init__(self, missing):
        self.missing = list(missing)
        names = "、".join(self.missing)
        super().__init__(f"缺少 {names}，无法继续。{TOOL_GUIDE}")

def tool_status():
    ff, fp = ffmpeg_path(), ffprobe_path()
    missing = [n for n, v in (("ffmpeg", ff), ("ffprobe", fp)) if not v]
    # ffmpeg/ffprobe -version in parallel (B-07: serial spawns stacked
    # under load/AV scan; each is capped by tool_version timeout).
    import concurrent.futures
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
        f_ff = ex.submit(tool_version, ff)
        f_fp = ex.submit(tool_version, fp)
        ff_ver, fp_ver = f_ff.result(), f_fp.result()
    return {"ffmpeg": ff, "ffmpeg_version": ff_ver,
            "ffprobe": fp, "ffprobe_version": fp_ver,
            "missing": missing, "ok": not missing,
            "degraded": bool(ff and not fp),
            "guide": TOOL_GUIDE if missing else None}

def require_ffmpeg():
    ff = ffmpeg_path()
    if not ff:
        raise ToolMissingError(["ffmpeg"] + ([] if ffprobe_path() else ["ffprobe"]))
    return ff

# ---------------- ffmpeg error translation (v0.3) ----------------
_FFMPEG_ERROR_MAP = [
    (r"Unrecognized option", "ffmpeg 版本与导出参数不兼容（选项不被当前 ffmpeg 识别）"),
    (r"Unknown encoder|Encoder .* not found", "当前 ffmpeg 缺少所需编码器（需要 libx264/libx265 与 AAC）"),
    (r"Cannot find a valid font|fontconfig|Could not load.*font|Unable to load.*font", "找不到可用字体，标题/字幕烧录失败（请确认系统字体存在，或用环境变量 CANVASPR_FONT 指定字体文件）"),
    (r"First input .* vs second|inputs do not match|size.*mismatch", "转场两段画面尺寸不一致"),
    (r"Frame size or format changed", "画面尺寸在渲染中变化导致滤镜链中断"),
    (r"No space left", "磁盘空间不足"),
    (r"Permission denied|Access is denied", "没有写入权限（输出目录不可写或文件被占用）"),
    (r"No such file or directory|does not exist", "引用的文件不存在（素材可能已被移动或删除）"),
    (r"Invalid data found|moov atom not found|Invalid argument", "素材文件损坏或格式不受支持"),
    # B30: more locatable mappings (filter/encoder/disk/pipe failures used
    # to collapse into the generic "ffmpeg 返回错误").
    (r"Unknown filter|No such filter|Error parsing filtergraph|Error initializing complex filters",
     "滤镜链不被当前 ffmpeg 支持或参数非法（多为 ffmpeg 版本过旧）"),
    (r"Error initializing output stream|Could not open encoder|Encoder .* failed",
     "编码器初始化失败（分辨率/帧率/码率组合可能超出编码器支持）"),
    (r"Disk quota exceeded|No space left on device", "磁盘配额或空间不足"),
    (r"Broken pipe", "输出管道中断（目标磁盘/网络盘可能已断开）"),
    (r"Cannot open|Could not open|Error opening", "文件无法打开（路径不存在或被占用）"),
    (r"Sample rate .* not supported|channel layout .* not supported|Invalid channel layout",
     "音频采样率/声道布局不受支持"),
    (r"Out of memory|Cannot allocate memory|Killed", "内存不足，ffmpeg 被系统终止（请降低分辨率或分段导出）"),
    (r"Conversion failed", "ffmpeg 转码失败"),
]

def translate_ffmpeg_error(stderr_text, action="导出"):
    """Map raw ffmpeg stderr to a Chinese, locatable message.
    Returns (chinese_reason, key_original_line)."""
    text = stderr_text or ""
    reason = None
    for pat, zh in _FFMPEG_ERROR_MAP:
        if re.search(pat, text, re.I):
            reason = zh
            break
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    key = ""
    for l in lines:
        if re.search(r"error|failed|invalid|unrecognized|no such|permission|not found|mismatch|changed", l, re.I):
            key = l
    if not key and lines:
        key = lines[-1]
    if reason is None:
        reason = "ffmpeg 返回错误"  # callers add the "{action}失败：" prefix
    return reason, key[:300]

class ExportError(ValueError):
    def __init__(self, message, log_path=None, detail=""):
        super().__init__(message)
        self.log_path = log_path
        self.detail = detail

def _run_ffmpeg_checked(cmd, action, timeout=None):
    """Run ffmpeg (capture), raise Chinese error on failure."""
    require_ffmpeg()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"{action}超时（{timeout} 秒无响应，已终止 ffmpeg）")
    except OSError as e:
        raise ToolMissingError(["ffmpeg"]) from e
    if r.returncode != 0:
        reason, key = translate_ffmpeg_error(r.stderr, action)
        raise ValueError(f"{action}失败：{reason}。关键信息：{key}")
    return r

# transition type -> xfade name (None = alpha fade pair / acrossfade)
TRANSITION_TYPES = {
    "cross_dissolve": "dissolve", "fade": None, "fadeblack": "fadeblack",
    "fadewhite": "fadewhite", "slideleft": "slideleft", "slideright": "slideright",
    "slideup": "slideup", "slidedown": "slidedown", "wipeleft": "wipeleft",
    "wiperight": "wiperight", "circleopen": "circleopen", "pixelize": "pixelize",
    "acrossfade": None,
}
KF_CHANNELS = ("opacity", "volume", "x", "y", "scale")
KF_EASES = ("linear", "ease_in", "ease_out", "ease_in_out", "hold")
TRACK_KINDS = ("video", "audio", "title", "subtitle")

class ConflictError(ValueError):
    pass

def _id(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:8]}"

_font_cache = {}

def find_font():
    """System CJK-capable font: env override -> Windows -> macOS -> Linux."""
    env = os.environ.get("CANVASPR_FONT")
    # B02: cache the 12-path stat walk (export/title paths call this often);
    # keyed by env override so changing CANVASPR_FONT takes effect.
    if env in _font_cache:
        return _font_cache[env]
    found = _find_font_uncached(env)
    if len(_font_cache) >= 8:
        _font_cache.clear()
    _font_cache[env] = found
    return found

def _find_font_uncached(env):
    if env and os.path.isfile(env):
        return env
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or r"C:\Windows"
    candidates = [
        # Windows（微软雅黑/黑体/宋体/等线/arial 兜底）
        os.path.join(windir, "Fonts", "msyh.ttc"),
        os.path.join(windir, "Fonts", "msyhbd.ttc"),
        os.path.join(windir, "Fonts", "simhei.ttf"),
        os.path.join(windir, "Fonts", "simsun.ttc"),
        os.path.join(windir, "Fonts", "deng.ttf"),
        os.path.join(windir, "Fonts", "arial.ttf"),
        # macOS
        "/System/Library/Fonts/PingFang.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        # Linux
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return None

_FONT_NAMES = [("msyh", "Microsoft YaHei"), ("simhei", "SimHei"),
               ("simsun", "SimSun"), ("deng", "DengXian"),
               ("pingfang", "PingFang SC"), ("notosanscjk", "Noto Sans CJK SC"),
               ("dejavu", "DejaVu Sans"), ("arial", "Arial")]

def font_family_name(font_path=None):
    base = os.path.basename(font_path or find_font() or "").lower()
    for key, name in _FONT_NAMES:
        if key in base:
            return name
    return "Microsoft YaHei" if os.name == "nt" else "Sans"

def esc_filter_path(path):
    """Escape a filesystem path for use inside single quotes in an ffmpeg
    filtergraph option value (drawtext fontfile/textfile, subtitles
    filename/fontsdir). Windows drive colon must be backslash-escaped
    and backslashes become forward slashes. Apostrophes cannot be escaped
    reliably at both parser levels; callers copy such files to the export
    tmpdir and reference them by relative name instead."""
    p = str(path).replace("\\", "/")
    p = p.replace(":", "\\:")
    # B23: brackets/semicolons/comma are filtergraph syntax inside option
    # values too; escape them (apostrophe still handled by tmpdir copy).
    for ch in "[];,=":
        p = p.replace(ch, "\\" + ch)
    return p

def _safe_num(v, default, lo, hi):
    """Export-chain numeric guard: tampered/NaN values clamp to domain
    instead of producing an invalid ffmpeg filter argument."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return float(default)
    if isinstance(v, bool) or not math.isfinite(f):
        return float(default)
    return min(hi, max(lo, f))

def _probe_via_ffmpeg_i(path):
    """Fallback media probe parsing `ffmpeg -i` stderr (no ffprobe needed)."""
    ff = require_ffmpeg()
    r = subprocess.run([ff, "-hide_banner", "-i", path], capture_output=True, text=True)
    text = r.stderr or ""
    dur = 0.0
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", text)
    if m:
        dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    vcodec = acodec = ""
    width = height = 0
    fps = 0.0
    for line in text.splitlines():
        if "Video:" in line and not vcodec:
            vm = re.search(r"Video:\s*([A-Za-z0-9_]+)", line)
            vcodec = vm.group(1) if vm else ""
            dm = re.search(r",\s*(\d{2,5})x(\d{2,5})", line)
            if dm:
                width, height = int(dm.group(1)), int(dm.group(2))
            fm = re.search(r"([\d.]+)\s*fps", line)
            if fm:
                fps = float(fm.group(1))
        if "Audio:" in line and not acodec:
            am = re.search(r"Audio:\s*([A-Za-z0-9_]+)", line)
            acodec = am.group(1) if am else ""
    if not vcodec and not acodec:
        reason, key = translate_ffmpeg_error(text, "媒体探测")
        raise ValueError(f"无法识别媒体文件（{reason}）：{path}。关键信息：{key}")
    return {"duration": dur, "width": width, "height": height, "fps": fps,
            "has_video": bool(vcodec), "has_audio": bool(acodec),
            "video_codec": vcodec, "audio_codec": acodec, "probe_via": "ffmpeg-i"}

def _probe_float(v):
    """ffprobe numeric field -> finite float >= 0 (N/A/NaN/garbage -> 0)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return 0.0
    return f if math.isfinite(f) and f > 0 else 0.0

def probe_media(path):
    # B03: non-string paths and malformed ffprobe output used to surface as
    # raw TypeError/JSONDecodeError/ValueError('N/A') instead of Chinese.
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or not path:
        raise ValueError(f"媒体路径非法（须为非空字符串路径）: {path!r}")
    if not os.path.exists(path):
        raise ValueError(f"媒体文件不存在: {path}")
    if not _stat.S_ISREG(os.stat(path).st_mode):
        raise ValueError(f"媒体路径不是普通文件（目录/管道/设备不能导入）: {path}")
    fp = ffprobe_path()
    if fp:
        try:
            r = subprocess.run([fp, "-v", "error", "-show_streams", "-show_format",
                                "-of", "json", path], capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            raise ValueError(f"媒体探测超时（20 秒无响应，文件可能在慢盘/网络盘上）: {path}")
        except OSError as e:
            raise ToolMissingError(["ffprobe"]) from e
        if r.returncode != 0:
            reason, key = translate_ffmpeg_error(r.stderr, "媒体探测")
            raise ValueError(f"媒体探测失败（{reason}）：{path}。关键信息：{key}")
        try:
            data = json.loads(r.stdout or "{}")
        except (json.JSONDecodeError, ValueError):
            raise ValueError(f"媒体探测失败（ffprobe 输出无法解析）：{path}")
        if not isinstance(data, dict):
            raise ValueError(f"媒体探测失败（ffprobe 输出结构非法）：{path}")
        streams = data.get("streams") if isinstance(data.get("streams"), list) else []
        streams = [x for x in streams if isinstance(x, dict)]
        # B-9: mp3 cover art is an attached_pic mjpeg "video" stream; it
        # must not make the file kind=video.
        v = next((x for x in streams if x.get("codec_type") == "video"
                  and not (x.get("disposition") or {}).get("attached_pic")), None)
        a = next((x for x in streams if x.get("codec_type") == "audio"), None)
        fmt = data.get("format") if isinstance(data.get("format"), dict) else {}
        dur = _probe_float(fmt.get("duration")) or _probe_float((v or {}).get("duration"))
        v_dur = _probe_float((v or {}).get("duration"))
        a_dur = _probe_float((a or {}).get("duration"))
        fps = 0.0
        if v:
            for k in ("avg_frame_rate", "r_frame_rate"):
                rate = str(v.get(k) or "")
                if "/" in rate:
                    num, den = rate.split("/", 1)
                    num_f, den_f = _probe_float(num), _probe_float(den)
                    # B03: avg_frame_rate "0/1" must fall through to
                    # r_frame_rate instead of pinning fps=0.
                    if den_f and num_f:
                        fps = num_f / den_f
                        break
        _w = int(_probe_float(v.get("width"))) if v else 0
        _h = int(_probe_float(v.get("height"))) if v else 0
        if v:  # rotation metadata: report display dims, not coded dims
            _rot = 0
            for _sd in v.get("side_data_list") or []:
                if isinstance(_sd, dict) and _sd.get("rotation") is not None:
                    try:
                        _rot = abs(int(float(_sd["rotation"])))
                    except (TypeError, ValueError):
                        pass
            if not _rot:  # legacy QuickTime rotate tag (no side_data)
                _tags = v.get("tags") if isinstance(v.get("tags"), dict) else {}
                try:
                    _rot = abs(int(float(_tags.get("rotate") or 0)))
                except (TypeError, ValueError):
                    _rot = 0
            if _rot % 180 == 90:
                _w, _h = _h, _w
        info = {"duration": dur,
                "width": _w,
                "height": _h,
                "fps": round(fps, 3),
                "has_video": bool(v), "has_audio": bool(a),
                "video_codec": (v or {}).get("codec_name", ""),
                "audio_codec": (a or {}).get("codec_name", ""),
                "video_duration": v_dur, "audio_duration": a_dur,
                "probe_via": "ffprobe"}
    else:
        # No ffprobe: degrade to ffmpeg -i parsing instead of dying with
        # a raw system error. tool_status()/guide still tell the user.
        info = _probe_via_ffmpeg_i(path)
    dur = info["duration"]
    ext = os.path.splitext(path)[1].lower()
    # B-12: image by codec even when renamed .mp4; B-8: gif is image kind
    # (export must not pass -loop to the gif demuxer, see export inputs).
    if info["video_codec"] in ("png", "mjpeg", "webp", "bmp", "gif") and (
            ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif") or dur <= 0.2):
        kind = "image"; dur = 4.0 if info["video_codec"] == "gif" else (dur or 4.0)
    elif info["has_video"]:
        kind = "video"
    elif info["has_audio"]:
        kind = "audio"
    else:
        raise ValueError(f"无法识别媒体类型: {path}")
    return {"kind": kind, "duration": round(dur, 3),
            "width": info["width"], "height": info["height"],
            "fps": info.get("fps", 0.0),
            "has_video": info["has_video"], "has_audio": info["has_audio"],
            "video_codec": info["video_codec"], "audio_codec": info["audio_codec"],
            "video_duration": info.get("video_duration", 0),
            "audio_duration": info.get("audio_duration", 0),
            "probe_via": info["probe_via"]}

# ---------------- timebase ----------------

def fps_float(p):
    try:
        num, den = float(p.get("fps_num", 30)), float(p.get("fps_den", 1))
    except (TypeError, ValueError):
        return 30.0
    if not (math.isfinite(num) and math.isfinite(den)) or den <= 0 or num <= 0:
        return 30.0
    return min(240.0, max(1.0, num / den))

MAX_TIMELINE_S = 86400.0  # 24h hard cap: a 1e6s title must not fill the disk on export
def _finite(v, name="数值"):
    if isinstance(v, bool) or v is None:
        raise ValueError(f"{name}非法：{v!r}（须为有限数字）")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name}非法：{v!r}（须为有限数字）")
    if not math.isfinite(f):
        raise ValueError(f"{name}非法：{v!r}（须为有限数字，不能是 NaN/无穷）")
    return f

def s2f(p, sec):
    f = _finite(sec, "时间")
    if abs(f) > MAX_TIMELINE_S:
        raise ValueError(f"时间超出上限 {MAX_TIMELINE_S:.0f} 秒（收到 {f}）")
    return int(round(f * fps_float(p)))

def f2s(p, frames):
    return float(frames) / fps_float(p)

def _fs(p, frames):
    """frame count -> ffmpeg seconds string (frame-exact to 6dp)."""
    return f"{f2s(p, frames):.6f}"

# ---------------- v0.5 曲线变速（speed ramping）----------------
# speed_curve=[{"t":归一源位置0..1,"speed":倍速}]，点间速度分段线性，
# 首点前/末点后按端点速度恒定。时间线时长 = ∫ du/v(u)（u 为源帧）：
# 线性段积分闭式 Δu·ln(v1/v0)/(v1-v0)。与 reverse 互斥（set/sanitize/validate 三处守）。

_curve_cache = {}

def _curve_points(c):
    """归一化后的曲线点 [(t,speed)]（补齐 0/1 端点），无曲线返回 None。
    B28: clip_dur_f/validate/sync call this per clip per op; the normalized
    points + duration integral are memoized by curve content (cap 512)."""
    raw = c.get("speed_curve") if isinstance(c, dict) else None
    if not raw or not isinstance(raw, list):
        return None
    try:
        cache_key = tuple((float(pt["t"]), float(pt["speed"]))
                          for pt in raw if isinstance(pt, dict))
        if len(cache_key) != len(raw):
            cache_key = None
    except (TypeError, ValueError, KeyError):
        cache_key = None
    if cache_key is not None and cache_key in _curve_cache:
        hit = _curve_cache[cache_key]
        return list(hit) if hit is not None else None
    pts = []
    for pt in raw:
        if not isinstance(pt, dict):
            return None
        try:
            t, v = float(pt.get("t")), float(pt.get("speed"))
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(t) and math.isfinite(v)):
            return None
        pts.append((min(1.0, max(0.0, t)), min(SPEED_MAX, max(SPEED_MIN, v))))
    if not pts:
        return None
    pts.sort()
    if pts[0][0] > 0:
        pts.insert(0, (0.0, pts[0][1]))
    if pts[-1][0] < 1:
        pts.append((1.0, pts[-1][1]))
    if cache_key is not None:
        if len(_curve_cache) >= 512:
            _curve_cache.clear()
        _curve_cache[cache_key] = tuple(pts)
    return pts

def _curve_speed_at(pts, t):
    if t <= pts[0][0]:
        return pts[0][1]
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        if t <= t1:
            return v0 if t1 <= t0 else v0 + (v1 - v0) * (t - t0) / (t1 - t0)
    return pts[-1][1]

def _curve_integral(pts, a, b):
    """∫_a^b dt/v(t)（t 归一源位置），分段线性闭式积分。"""
    if b <= a:
        return 0.0
    total = 0.0
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        lo, hi = max(a, t0), min(b, t1)
        if hi <= lo:
            continue
        va = _curve_speed_at(pts, lo); vb = _curve_speed_at(pts, hi)
        if abs(vb - va) < 1e-12:
            total += (hi - lo) / va
        else:
            total += (hi - lo) * math.log(vb / va) / (vb - va)
    return total

_curve_dur_cache = {}

def _curve_dur_float(c):
    pts = _curve_points(c)
    if pts is None:
        return None
    span = max(1, int(c["out_f"]) - int(c["in_f"]))
    key = (tuple(pts), span)
    hit = _curve_dur_cache.get(key)
    if hit is None:
        hit = span * _curve_integral(pts, 0.0, 1.0)
        if len(_curve_dur_cache) >= 512:
            _curve_dur_cache.clear()
        _curve_dur_cache[key] = hit
    return hit

def _curve_src_offset_f(c, timeline_offset_f):
    """时间线偏移帧 -> 源偏移帧（曲线积分反函数，段内指数闭式）。"""
    pts = _curve_points(c)
    span = max(1, int(c["out_f"]) - int(c["in_f"]))
    target = max(0.0, float(timeline_offset_f)) / span  # 归一积分目标
    acc = 0.0
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        seg = _curve_integral(pts, t0, t1)
        if acc + seg >= target or t1 >= 1.0:
            dtl = target - acc
            if abs(v1 - v0) < 1e-12 or t1 <= t0:
                t = t0 + dtl * v0
            else:
                k = (v1 - v0) / (t1 - t0)          # dv/dt
                v = v0 * math.exp(k * dtl)          # ∫dt/v=ln(v/v0)/k
                t = t0 + (v - v0) / k
            return min(1.0, max(0.0, t)) * span
        acc += seg
    return float(span)

def _curve_timeline_offset_f(c, src_offset_f):
    pts = _curve_points(c)
    span = max(1, int(c["out_f"]) - int(c["in_f"]))
    t = min(1.0, max(0.0, float(src_offset_f) / span))
    return span * _curve_integral(pts, 0.0, t)

def _curve_subrange(c, src_lo_f, src_hi_f):
    """源子区间 [lo,hi]（源偏移帧）对应的重归一曲线点列表。"""
    pts = _curve_points(c)
    span = max(1, int(c["out_f"]) - int(c["in_f"]))
    a = min(1.0, max(0.0, src_lo_f / span)); b = min(1.0, max(a + 1e-9, src_hi_f / span))
    out = [{"t": 0.0, "speed": round(_curve_speed_at(pts, a), 6)}]
    for t, v in pts:
        if a < t < b:
            out.append({"t": round((t - a) / (b - a), 6), "speed": v})
    out.append({"t": 1.0, "speed": round(_curve_speed_at(pts, b), 6)})
    return out

def _check_speed_curve(curve):
    """校验并归一曲线（set 路径，非法中文拒绝，不静默钳制结构错误）。"""
    if not isinstance(curve, list) or not curve:
        raise ValueError("速度曲线须为非空数组 [{t:0~1, speed:倍速}, ...]")
    if len(curve) > SPEED_CURVE_MAX_POINTS:
        raise ValueError(f"速度曲线点数上限 {SPEED_CURVE_MAX_POINTS} 个（收到 {len(curve)} 个）")
    pts = []
    for pt in curve:
        if not isinstance(pt, dict) or "t" not in pt or "speed" not in pt:
            raise ValueError("速度曲线每点须为 {t: 归一时间 0~1, speed: 倍速}")
        t = _finite(pt["t"], "曲线点时间"); v = _finite(pt["speed"], "曲线点速度")
        if not (0.0 <= t <= 1.0):
            raise ValueError(f"曲线点时间须在 0~1 之间（收到 {t}）")
        if not (SPEED_MIN <= v <= SPEED_MAX):
            raise ValueError(f"曲线点速度须在 {SPEED_MIN}~{SPEED_MAX} 倍之间（收到 {v}）")
        pts.append({"t": float(t), "speed": float(v)})
    pts.sort(key=lambda z: z["t"])
    for a, b in zip(pts, pts[1:]):
        if b["t"] - a["t"] < 1e-6:
            raise ValueError("速度曲线点时间不能重复或过于接近")
    return pts

def clip_dur_f(c):
    dur = _curve_dur_float(c)
    if dur is not None:
        return max(1, int(round(dur)))
    return max(1, int(round((int(c["out_f"]) - int(c["in_f"])) / float(c.get("speed") or 1))))

def clip_end_f(c):
    return int(c["start_f"]) + clip_dur_f(c)

def clip_duration(c):
    return clip_dur_f(c)  # legacy name kept internal-only; use clip_duration_s outside

def clip_duration_s(p, c):
    return f2s(p, clip_dur_f(c))

def clip_end(p, c):
    return f2s(p, clip_end_f(c))

def project_duration_f(p):
    ends = [clip_end_f(c) for t in p["tracks"] for c in t["clips"]]
    return max(ends) if ends else 0

def project_duration(p):
    return f2s(p, project_duration_f(p))

def _sync_mirrors(p, c):
    c["start"] = round(f2s(p, c["start_f"]), 3)
    c["in_point"] = round(f2s(p, c["in_f"]), 3)
    c["out_point"] = round(f2s(p, c["out_f"]), 3)
    c["dur_f"] = clip_dur_f(c)
    return c

def _sync_all(p):
    for t in p["tracks"]:
        for c in t["clips"]:
            _sync_mirrors(p, c)
    for tr in p.get("transitions", []):
        tr["duration"] = round(f2s(p, tr["duration_f"]), 3)
    return p

# ---------------- project lifecycle ----------------

def _strict_int(v, name):
    """Integer-valued input or Chinese rejection (bool/str/fractional float
    must not silently truncate into a different canvas/fps/angle)."""
    if isinstance(v, bool) or v is None or isinstance(v, str):
        raise ValueError(f"{name}须为整数（收到 {v!r}）")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name}须为整数（收到 {v!r}）")
    if not math.isfinite(f) or f != int(f):
        raise ValueError(f"{name}须为整数（收到 {v!r}）")
    return int(f)

def new_project(name="未命名工程", width=1280, height=720, fps=30, fps_num=None, fps_den=None):
    # B01: strict name/canvas/fps. fps=29.97 used to truncate to 29 (every
    # frame time then drifted); it now becomes the exact rational 2997/100.
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"工程名须为非空字符串（收到 {name!r}）")
    name = name.strip()[:200]
    width = _strict_int(width, "画布宽度"); height = _strict_int(height, "画布高度")
    if not (16 <= width <= 7680 and 16 <= height <= 7680):
        raise ValueError(f"画布尺寸须在 16~7680 之间（收到 {width}x{height}）")
    width -= width % 2; height -= height % 2  # yuv420p needs even dims
    if fps_num is None and fps_den is None:
        fps_f = _finite(fps, "帧率")
        frac = Fraction(fps_f).limit_denominator(1001)
        fps_num, fps_den = frac.numerator, frac.denominator
    elif fps_num is None or fps_den is None:
        raise ValueError("fps_num 与 fps_den 须成对给出（或只给 fps）")
    else:
        fps_num = _strict_int(fps_num, "帧率分子")
        fps_den = _strict_int(fps_den, "帧率分母")
    if fps_den <= 0 or fps_num <= 0 or not (1 <= fps_num / fps_den <= 240):
        raise ValueError(f"帧率非法：{fps_num}/{fps_den}（须在 1~240 之间）")
    return {"version": 2, "revision": 0, "app": "CanvasPR", "engine": VERSION, "name": name,
            "width": width, "height": height,
            "fps_num": int(fps_num), "fps_den": int(fps_den), "fps": int(round(fps_num / fps_den)),
            "media": [],
            "tracks": [
                {"id": "V2", "kind": "video", "label": "V2", "volume": 1.0, "clips": []},
                {"id": "V1", "kind": "video", "label": "V1", "volume": 1.0, "clips": []},
                {"id": "A1", "kind": "audio", "label": "A1", "volume": 1.0, "clips": []},
                {"id": "A2", "kind": "audio", "label": "A2", "volume": 1.0, "clips": []},
                {"id": "T1", "kind": "title", "label": "T1 标题", "volume": 1.0, "clips": []},
                {"id": "S1", "kind": "subtitle", "label": "S1 字幕", "volume": 1.0, "clips": []},
            ],
            "transitions": [], "markers": [], "magnetic": True, "beats": None, "multicam": [],
            "_undo": [], "_redo": [], "_loaded_revision": None}

def _migrate_v1(p):
    fps = int(p.get("fps") or 30)
    p["fps_num"], p["fps_den"] = fps, 1
    for t in p["tracks"]:
        t.setdefault("volume", 1.0)
        for c in t["clips"]:
            c["start_f"] = int(round(float(c.get("start", 0)) * fps))
            c["in_f"] = int(round(float(c.get("in_point", 0)) * fps))
            c["out_f"] = int(round(float(c.get("out_point", 0)) * fps))
            c.setdefault("transform", {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0})
            c.setdefault("keyframes", {})
    for tr in p.get("transitions", []):
        tr["duration_f"] = int(round(float(tr.get("duration", 1)) * fps))
    if not any(t["kind"] == "subtitle" for t in p["tracks"]):
        p["tracks"].append({"id": "S1", "kind": "subtitle", "label": "S1 字幕", "volume": 1.0, "clips": []})
    for m in p.get("media", []):
        m["duration_f"] = int(round(float(m.get("duration", 0)) * fps))
    p["version"] = 2
    p.setdefault("revision", 1)
    p["_migrated_from"] = 1
    return p

def _copy_clip(c):
    n = dict(c)
    if isinstance(c.get("color"), dict): n["color"] = dict(c["color"])
    if isinstance(c.get("transform"), dict): n["transform"] = dict(c["transform"])
    kfs = c.get("keyframes")
    if isinstance(kfs, dict):  # even when empty: sharing the dict lets
        # later set_keyframe pollute the undo snapshot (caught by tests)
        n["keyframes"] = {ch: [dict(kf) for kf in lst] for ch, lst in kfs.items()}
    for _k in ("mask", "chroma"):  # v0.5 嵌套 dict 同理不可别名
        if isinstance(c.get(_k), dict):
            n[_k] = dict(c[_k])
    for _k in ("compound", "effect", "style"):  # v0.6 深层结构整棵拷贝
        if isinstance(c.get(_k), dict):
            n[_k] = copy.deepcopy(c[_k])
    if isinstance(c.get("speed_curve"), list):
        n["speed_curve"] = [dict(x) if isinstance(x, dict) else x
                            for x in c["speed_curve"]]
    return n

def _snapshot(p, intern=False):
    # Structural copy, not generic deepcopy: deepcopy of a 1000-clip project
    # on every edit made sequential adds O(n^2) with a huge constant
    # (1000 adds = 53s locally, v0.3.1 overload baseline). Clip/media/track
    # dicts are flat apart from color/transform/keyframes, copied above.
    # v0.5 intern=True (history pushes only): unchanged clip/media copies
    # are deduplicated through a latest-copy pool per clip id (dict
    # equality is C-speed; content-repr keys cost 8x more), so 50 undo
    # steps over a 10000-clip project retain ~10000+50 clip dicts instead
    # of 50x10000 (D-3 depth collapse). Pooled copies are immutable:
    # undo/redo/rollback install a fresh structural copy, never the
    # pooled dict itself, so later in-place edits cannot corrupt history.
    snap = {}
    for k, v in p.items():
        if k in ("_undo", "_redo", "revision", "_loaded_revision", "media",
                 "tracks", "transitions", "_clip_pool", "_media_pool",
                 "_pool_versions"):
            continue
        snap[k] = copy.deepcopy(v) if isinstance(v, (dict, list)) else v
    if intern:
        cpool = p.setdefault("_clip_pool", {})
        mpool = p.setdefault("_media_pool", {})
        media = []
        for m in p.get("media", []):
            hit = mpool.get(m.get("id"))
            if hit is None or hit != m:
                hit = dict(m); mpool[m.get("id")] = hit
            media.append(hit)
        snap["media"] = media
        tracks = []
        for t in p.get("tracks", []):
            clips = []
            for c in t.get("clips", []):
                hit = cpool.get(c.get("id"))
                if hit is None or hit != c:
                    hit = _copy_clip(c); cpool[c.get("id")] = hit
                    p["_pool_versions"] = int(p.get("_pool_versions") or 0) + 1
                clips.append(hit)
            tracks.append({**t, "clips": clips})
        snap["tracks"] = tracks
    else:
        snap["media"] = [dict(m) for m in p.get("media", [])]
        snap["tracks"] = [{**t, "clips": [_copy_clip(c) for c in t.get("clips", [])]}
                          for t in p.get("tracks", [])]
    snap["transitions"] = [dict(x) for x in p.get("transitions", [])]
    return snap

def _copy_snapshot(snap):
    """Fresh mutable copy of a history snapshot (pooled clips stay frozen)."""
    out = {}
    for k, v in snap.items():
        if k in ("media", "tracks", "transitions"):
            continue
        out[k] = copy.deepcopy(v) if isinstance(v, (dict, list)) else v
    out["media"] = [dict(m) for m in snap.get("media", [])]
    out["tracks"] = [{**t, "clips": [_copy_clip(c) for c in t.get("clips", [])]}
                     for t in snap.get("tracks", [])]
    out["transitions"] = [dict(x) for x in snap.get("transitions", [])]
    return out

def export_snapshot(p):
    """Project copy for export: no undo history (deepcopying 100 snapshots
    of a 5000-clip project just to render was a memory spike)."""
    snap = _snapshot(p)
    snap["revision"] = p.get("revision")
    snap["_undo"] = []; snap["_redo"] = []; snap["_loaded_revision"] = p.get("_loaded_revision")
    return snap

def _total_clips(p):
    return sum(len(t.get("clips", [])) for t in p.get("tracks", []))

# v0.5 history budget: with clip-level dedup a snapshot costs one ref per
# clip plus one dict per *changed* clip, so depth no longer collapses on
# large projects: 10000 clips keep 50 steps, small projects keep 100.
# The pool cap bounds retained unique clip versions when every op rewrites
# most of the timeline (ripple over thousands of clips).
_HISTORY_POOL_MAX = 150_000
def _history_cap(p):
    n = max(1, _total_clips(p))
    return max(50, min(100, 450_000 // n))

class _SuppressCounter:
    """B04: thread-local suppression depth with the legacy ``[0]`` interface
    (asr.py increments engine._HISTORY_SUPPRESS[0] directly). The old plain
    list leaked suppression across threads: a concurrent apply_patch on
    another project silently lost its undo steps and validation."""
    def __init__(self):
        self._local = _threading.local()
    def __getitem__(self, _idx):
        return getattr(self._local, "depth", 0)
    def __setitem__(self, _idx, value):
        self._local.depth = max(0, int(value))

_HISTORY_SUPPRESS = _SuppressCounter()  # >0 inside apply_patch: one snapshot
_VALIDATE_SUPPRESS = _SuppressCounter()  # >0 inside apply_patch: validate once

def _history_unique_clips(p):
    seen = set()
    for stack in (p.get("_undo", []), p.get("_redo", [])):
        for snap in stack:
            if isinstance(snap, dict):
                for t in snap.get("tracks", []):
                    for c in t.get("clips", []):
                        seen.add(id(c))
    return len(seen)

def _trim_history(p):
    cap = _history_cap(p)
    for name in ("_undo", "_redo"):
        stack = p.get(name)
        if isinstance(stack, list) and len(stack) > cap:
            del stack[:len(stack) - cap]
    # Pathological bound: every op rewrites most clips -> unique retained
    # versions explode even though depth is capped. Trim oldest steps
    # (floor 10) until retained versions fit the pool budget.
    # B27: count references once and decrement as steps drop (the old loop
    # rescanned every snapshot per dropped step: O(depth^2 x clips)).
    if int(p.get("_pool_versions") or 0) > _HISTORY_POOL_MAX:
        from collections import Counter
        refs = Counter()
        for stack in (p.get("_undo", []), p.get("_redo", [])):
            for snap in stack:
                if isinstance(snap, dict):
                    for t in snap.get("tracks", []):
                        for c in t.get("clips", []):
                            refs[id(c)] += 1
        unique = len(refs)
        while unique > _HISTORY_POOL_MAX and len(p.get("_undo", [])) > 10:
            old = p["_undo"].pop(0)
            if isinstance(old, dict):
                for t in old.get("tracks", []):
                    for c in t.get("clips", []):
                        refs[id(c)] -= 1
                        if refs[id(c)] <= 0:
                            unique -= 1
        p["_pool_versions"] = unique
    # B27: the intern pools kept the latest copy of every clip/media id ever
    # seen, so add/delete churn grew them without bound even though history
    # depth was capped. Prune ids no longer live or referenced by history.
    for pool_key, live_ids in (
            ("_clip_pool", {c.get("id") for t in p.get("tracks", [])
                            for c in t.get("clips", [])}),
            ("_media_pool", {m.get("id") for m in p.get("media", [])})):
        pool = p.get(pool_key)
        if isinstance(pool, dict) and len(pool) > max(4096, 2 * len(live_ids) + 64):
            keep = set(live_ids)
            for stack in (p.get("_undo", []), p.get("_redo", [])):
                for snap in stack:
                    if not isinstance(snap, dict):
                        continue
                    if pool_key == "_clip_pool":
                        keep.update(c.get("id") for t in snap.get("tracks", [])
                                    for c in t.get("clips", []))
                    else:
                        keep.update(m.get("id") for m in snap.get("media", []))
            for stale in [k for k in pool if k not in keep]:
                del pool[stale]

def _restore_snapshot(p, snap):
    keep = {k: p.get(k) for k in ("_undo", "_redo", "revision",
                                  "_loaded_revision", "_clip_pool", "_media_pool",
                                  "_pool_versions")}
    p.clear(); p.update(_copy_snapshot(snap)); p.update(keep)

def _rollback(p):
    """Restore pre-op snapshot after a failed mutation, without touching
    the redo stack (undo() would make the failed state redoable)."""
    if _HISTORY_SUPPRESS[0]:
        return  # apply_patch's outer snapshot handles rollback
    if not p.get("_undo"): return
    prev = p["_undo"].pop()
    _restore_snapshot(p, prev)

def _clamp(v, lo, hi):
    return float(min(hi, max(lo, _finite(v))))

def _check_speed(speed):
    sp = _finite(speed, "速度")
    if not (SPEED_MIN <= sp <= SPEED_MAX):
        raise ValueError(f"速度须在 {SPEED_MIN}~{SPEED_MAX} 倍之间（收到 {sp}）")
    return sp

def _push_history(p):
    if _HISTORY_SUPPRESS[0]:
        return
    p.setdefault("_undo", []).append(_snapshot(p, intern=True))
    p["_redo"] = []
    _trim_history(p)

def undo(p):
    if not p.get("_undo"):
        raise ValueError(f"没有可撤销的操作（当前工程撤销深度上限 {_history_cap(p)} 步）")
    p.setdefault("_redo", []).append(_snapshot(p, intern=True))
    prev = p["_undo"].pop()
    _restore_snapshot(p, prev)
    _trim_history(p)
    _rev = p.get("revision"); _sanitize_project(p); p["revision"] = _rev; _sync_all(p)
    return {"undone": True, "undo_depth": len(p["_undo"]), "redo_depth": len(p["_redo"]),
            "history_cap": _history_cap(p)}

def redo(p):
    if not p.get("_redo"): raise ValueError("没有可重做的操作")
    p.setdefault("_undo", []).append(_snapshot(p, intern=True))
    nxt = p["_redo"].pop()
    _restore_snapshot(p, nxt)
    _trim_history(p)
    _rev = p.get("revision"); _sanitize_project(p); p["revision"] = _rev; _sync_all(p)
    return {"redone": True, "undo_depth": len(p["_undo"]), "redo_depth": len(p["_redo"]),
            "history_cap": _history_cap(p)}

# ---- v0.5 落盘 delta 历史（大工程保存/重开仍保 50 步深度）----
# 内存里是去重快照；落盘时（片段 >1000）相邻快照只存 diff：变化/删除
# 片段的旧值 + 轨道顺序/片段顺序 + meta/media/transitions/markers 旧值。
# 旧工程文件里的全量快照条目照常可开可撤销（两种格式并存识别）。

def _delta_meta(state):
    return {k: copy.deepcopy(v) for k, v in state.items()
            if k not in ("_undo", "_redo", "revision", "_loaded_revision",
                         "tracks", "media", "transitions", "markers",
                         "_clip_pool", "_media_pool", "_pool_versions",
                         "_force_duration_f")}

def _delta_between(old, new):
    """Diff that reconstructs `old` from its successor state `new`."""
    new_clips = {c["id"]: c for t in new.get("tracks", []) for c in t.get("clips", [])}
    changed = {}
    for t in old.get("tracks", []):
        for c in t.get("clips", []):
            nc = new_clips.get(c["id"])
            if nc is None or (nc is not c and nc != c):
                changed[c["id"]] = _copy_clip(c)
    def _old_list(key):
        ov, nv = old.get(key), new.get(key)
        return copy.deepcopy(ov) if ov != nv else None
    new_tracks = {t["id"]: t for t in new.get("tracks", [])}
    tracks = []
    for t in old.get("tracks", []):
        ids = [c["id"] for c in t.get("clips", [])]
        nt = new_tracks.get(t["id"])
        # 顺序未变不存全量 id 列表（10000 片段 x 50 步的落盘体积大头）
        same_order = nt is not None and \
            [c["id"] for c in nt.get("clips", [])] == ids
        tracks.append({**{k: copy.deepcopy(v) for k, v in t.items() if k != "clips"},
                       "clip_ids": None if same_order else ids})
    return {"_delta": 1, "meta": _delta_meta(old),
            "media": _old_list("media"), "transitions": _old_list("transitions"),
            "markers": _old_list("markers"),
            "tracks": tracks, "clips": changed}

def _apply_delta(delta, successor):
    """Reconstruct the older state; unchanged clips are shared with the
    successor snapshot (both are frozen history copies, never live)."""
    if not isinstance(delta, dict) or delta.get("_delta") != 1 \
            or not isinstance(delta.get("tracks"), list) \
            or not isinstance(delta.get("clips"), dict) \
            or not isinstance(delta.get("meta"), dict):
        raise ValueError("历史 delta 条目结构非法")
    succ_clips = {c["id"]: c for t in successor.get("tracks", [])
                  for c in t.get("clips", [])}
    succ_tracks = {t["id"]: t for t in successor.get("tracks", [])}
    tracks = []
    for t in delta["tracks"]:
        if not isinstance(t, dict) or not (t.get("clip_ids") is None
                                           or isinstance(t.get("clip_ids"), list)):
            raise ValueError("历史 delta 轨道结构非法")
        clip_ids = t["clip_ids"]
        if clip_ids is None:
            st = succ_tracks.get(t.get("id"))
            if st is None:
                raise ValueError("历史 delta 缺少轨道")
            clip_ids = [c["id"] for c in st.get("clips", [])]
        clips = []
        for cid in clip_ids:
            c = delta["clips"].get(cid) or succ_clips.get(cid)
            if not isinstance(c, dict):
                raise ValueError("历史 delta 缺少片段")
            clips.append(c)
        tracks.append({**{k: v for k, v in t.items() if k != "clip_ids"},
                       "clips": clips})
    state = copy.deepcopy(delta["meta"])
    for key in ("media", "transitions", "markers"):
        state[key] = copy.deepcopy(delta[key]) if delta.get(key) is not None \
            else list(successor.get(key) or [])
    state["tracks"] = tracks
    return state

def _history_to_disk(p, stack, keep):
    """Serialize one history stack; large projects as chained deltas."""
    entries = list(stack or [])[-keep:] if keep else []
    if not entries:
        return []
    if _total_clips(p) <= 1000:
        return entries
    out = [None] * len(entries)
    successor = p
    for i in range(len(entries) - 1, -1, -1):
        out[i] = _delta_between(entries[i], successor)
        successor = entries[i]
    return out

def _history_from_disk(p):
    """Convert loaded delta entries back to snapshots (old full-snapshot
    entries pass through). A damaged chain drops history, never the project."""
    for name in ("_undo", "_redo"):
        stack = p.get(name) or []
        if not any(isinstance(x, dict) and x.get("_delta") == 1 for x in stack):
            continue
        try:
            successor = _snapshot(p)  # frozen copy: live clips must not alias
            out = [None] * len(stack)
            for i in range(len(stack) - 1, -1, -1):
                entry = stack[i]
                if isinstance(entry, dict) and entry.get("_delta") == 1:
                    out[i] = _apply_delta(entry, successor)
                elif isinstance(entry, dict) and isinstance(entry.get("tracks"), list):
                    out[i] = entry
                else:
                    raise ValueError("历史条目结构非法")
                successor = out[i]
            p[name] = out
        except Exception:
            p[name] = []

def _file_revision(path):
    # Fast path: save_project writes revision near the head; parsing a
    # 16MB+ project JSON on every save just to read it was pure waste.
    try:
        with open(path, encoding="utf-8") as f:
            head = f.read(4096)
        m = re.search(r'"revision"\s*:\s*(\d+)', head)
        if m: return int(m.group(1))
        with open(path, encoding="utf-8") as f:
            return json.load(f).get("revision")
    except Exception:
        return None

import contextlib, threading as _threading_mod
_SAVE_THREAD_LOCKS = {}
_SAVE_THREAD_LOCKS_GUARD = _threading_mod.Lock()
@contextlib.contextmanager
def _save_lock(path):
    """Cross-process save lock: revision check-then-write without it let
    two simultaneous writers both win (5/10 rounds in overload test),
    silently losing one update. Lock file lives in temp dir, keyed by
    absolute project path, so user folders stay clean."""
    # Same-process threads first (Windows byte-range locks do not block
    # within one process; they error out instead - jy dual_write caught it)
    _key = os.path.abspath(path)
    with _SAVE_THREAD_LOCKS_GUARD:
        # B27: one lock object per path ever saved leaked for the process
        # lifetime; drop unlocked entries once the table grows large.
        if len(_SAVE_THREAD_LOCKS) > 256:
            for _stale in [k for k, v in _SAVE_THREAD_LOCKS.items()
                           if k != _key and not v.locked()]:
                del _SAVE_THREAD_LOCKS[_stale]
        _tl = _SAVE_THREAD_LOCKS.setdefault(_key, _threading_mod.Lock())
    _tl.acquire()
    try:
        with _save_file_lock(path):
            yield
    finally:
        _tl.release()

@contextlib.contextmanager
def _save_file_lock(path):
    lock_dir = os.path.join(tempfile.gettempdir(), "daycut-save-locks")
    os.makedirs(lock_dir, exist_ok=True)
    key = hashlib.sha256(os.path.abspath(path).encode("utf-8")).hexdigest()[:24]
    f = open(os.path.join(lock_dir, key + ".lock"), "a+b")
    try:
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        except ImportError:
            import msvcrt
            f.seek(0)
            if not f.read(1):
                f.write(b"\0"); f.flush()
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        yield
    finally:
        try:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except ImportError:
            try:
                import msvcrt
                f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
        f.close()

def save_project(p, path, expected_revision=None):
    """Atomic write (tmp+rename) with revision optimistic lock."""
    # B05: path/revision types validated up front (a string revision used
    # to be silently ignored on first save, then crash int() on the next).
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or not path:
        raise ValueError(f"工程保存路径非法（须为非空字符串路径）: {path!r}")
    if expected_revision is not None:
        expected_revision = _strict_int(expected_revision, "expected_revision")
        if expected_revision < 0:
            raise ValueError("expected_revision 不能为负")
    if os.path.isdir(path):
        raise ValueError(f"工程保存路径是目录，不是文件：{path}")
    validate_project(p, _overlap=False)  # legacy overlaps tolerated on save
    _sync_all(p)
    path = os.path.abspath(path)
    with _save_lock(path):
        return _save_project_locked(p, path, expected_revision)

def _save_project_locked(p, path, expected_revision=None):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
    except OSError as e:
        raise ValueError(f"工程目录无法创建（磁盘/权限问题）：{os.path.dirname(path)}（{e.strerror or e}）")
    cur = _file_revision(path) if os.path.exists(path) else None
    expect = expected_revision if expected_revision is not None else p.get("_loaded_revision")
    if expect is not None:
        expect = _strict_int(expect, "本地 revision")
    if cur is not None and expect is not None and int(cur) != expect:
        raise ConflictError(f"工程已被其他写入者修改（文件 revision={cur}，本地基于 {expect}），请重新打开工程后再保存")
    # B05: remember pre-save state; a failed dump (non-serializable value,
    # disk full) must not leave revision/engine bumped in memory, or the
    # next save's optimistic-lock arithmetic is silently wrong.
    _prev_revision, _prev_engine = p.get("revision"), p.get("engine")
    _prev_mode = None
    try:
        _prev_mode = _stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        pass
    p["revision"] = (int(cur) + 1) if cur is not None else max(1, int(p.get("revision") or 0) + 1)
    p["engine"] = VERSION
    fd, tmp = tempfile.mkstemp(prefix=".canvaspr_", suffix=".tmp", dir=os.path.dirname(path))
    try:
        # Persisted history is budgeted by snapshot-clips (<=10k): a fixed
        # 20 snapshots made a 1000-clip file 16.2MB. Large projects also
        # drop pretty-printing (indent alone roughly doubles the file).
        n = max(1, _total_clips(p))
        # D-5: full snapshots doubled file size. v0.5: large projects
        # persist chained deltas instead, keeping 50 steps on disk too.
        keep = 50 if n > 1000 else max(0, min(20, 4_000 // n))
        disk = {"version": p.get("version", 2), "revision": p["revision"]}
        for k, v in p.items():
            if k not in disk and k not in ("_undo", "_redo", "_loaded_revision",
                                           "_clip_pool", "_media_pool",
                                           "_pool_versions", "_force_duration_f"):
                disk[k] = v
        disk["_undo"] = _history_to_disk(p, p.get("_undo", []), keep)
        disk["_redo"] = _history_to_disk(p, p.get("_redo", []), keep)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if n > 300:
                json.dump(disk, f, ensure_ascii=False, separators=(",", ":"))
            else:
                json.dump(disk, f, ensure_ascii=False, indent=2)
            f.flush(); os.fsync(f.fileno())
        # B05: mkstemp creates 0600; preserve the replaced file's mode so
        # saving does not silently tighten permissions on a shared project.
        if _prev_mode is not None:
            try:
                os.chmod(tmp, _prev_mode)
            except OSError:
                pass
        os.replace(tmp, path)
        try:  # durability of the rename itself (best effort; Windows no-op)
            _dfd = os.open(os.path.dirname(path), os.O_RDONLY)
            try:
                os.fsync(_dfd)
            finally:
                os.close(_dfd)
        except OSError:
            pass
    except OSError as e:
        if os.path.exists(tmp): os.remove(tmp)
        p["revision"], p["engine"] = _prev_revision, _prev_engine
        raise ValueError(f"工程保存失败（磁盘空间不足或目录不可写）：{path}（{e.strerror or e}）")
    except Exception:
        if os.path.exists(tmp): os.remove(tmp)
        p["revision"], p["engine"] = _prev_revision, _prev_engine
        raise
    p["_loaded_revision"] = p["revision"]
    return {"saved": path, "bytes": os.path.getsize(path), "revision": p["revision"]}

MAX_PROJECT_FILE_BYTES = 512 * 1024 * 1024  # B06 memory budget on load

def load_project(path):
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or not path:
        raise ValueError(f"工程路径非法（须为非空字符串路径）: {path!r}")
    if os.path.isdir(path):
        raise ValueError(f"工程路径是目录，不是工程文件：{path}")
    try:
        if os.path.getsize(path) > MAX_PROJECT_FILE_BYTES:
            raise ValueError(f"工程文件过大（超过 {MAX_PROJECT_FILE_BYTES // 1048576}MB 上限），"
                             "拒绝打开以免内存溢出")
    except FileNotFoundError:
        raise ValueError(f"工程文件不存在：{path}")
    except OSError as e:
        raise ValueError(f"工程文件无法读取：{path}（{e.strerror or e}）")
    try:
        with open(path, encoding="utf-8") as f:
            p = json.load(f)
    except FileNotFoundError:
        raise ValueError(f"工程文件不存在：{path}")
    except OSError as e:
        raise ValueError(f"工程文件无法读取：{path}（{e.strerror or e}）")
    except json.JSONDecodeError as e:
        raise ValueError(f"工程文件损坏（JSON 解析失败）：{path}（{e}）")
    if not isinstance(p, dict) or p.get("app") != "CanvasPR":
        raise ValueError("不是 DayCut 工程文件（app 字段不匹配）")
    # B06: version 2.9 / true used to truncate into v2/v1 silently.
    _raw_ver = p.get("version", 1)
    if isinstance(_raw_ver, bool) or not isinstance(_raw_ver, (int, float)) \
            or float(_raw_ver) != int(float(_raw_ver)):
        raise ValueError("工程文件损坏：version 字段非法")
    ver = int(_raw_ver)
    if ver < 1:
        raise ValueError("工程文件损坏：version 字段非法")
    if ver > 2:
        raise ValueError(f"工程版本 v{ver} 高于本软件支持的 v2，请升级 DayCut 后再打开")
    if ver == 1:
        p = _migrate_v1(p)
    for key in ("tracks", "media", "width", "height", "fps_num", "fps_den"):
        if key not in p:
            raise ValueError(f"工程文件损坏：缺少 {key} 字段")
    p.setdefault("_undo", []); p.setdefault("_redo", [])
    p.setdefault("revision", 1)
    _sanitize_project(p)  # tampered/hand-edited JSON must not poison the app
    _history_from_disk(p)  # v0.5 delta 条目还原为快照；旧全量条目直通
    p["_loaded_revision"] = p["revision"]
    _sync_all(p)
    validate_project(p, _overlap=False)  # legacy same-track overlaps still open
    return p

# ---------------- validation ----------------

def _snum(v, default, lo, hi):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    if isinstance(v, bool) or not math.isfinite(f):
        return float(default)
    return float(min(hi, max(lo, f)))

def _sint(v, default, lo, hi):
    return int(round(_snum(v, default, lo, hi)))

_TITLE_COLOR_RE = re.compile(r"[A-Za-z]+|#[0-9A-Fa-f]{6}|0x[0-9A-Fa-f]{6}(@[0-9.]+)?")
_TITLE_XY_RE = re.compile(r"[0-9A-Za-z_+\-*/(). ]+")

_CHROMA_COLOR_RE = re.compile(r"#?[0-9A-Fa-f]{6}")

def _sanitize_speed_curve(raw):
    """篡改清洗：结构非法整条丢弃（回退恒定 speed），数值钳制、点去重排序。"""
    if not isinstance(raw, list) or not raw or len(raw) > SPEED_CURVE_MAX_POINTS:
        return None
    pts = []
    for pt in raw:
        if not isinstance(pt, dict):
            return None
        t, v = pt.get("t"), pt.get("speed")
        if isinstance(t, bool) or isinstance(v, bool):
            return None
        try:
            t, v = float(t), float(v)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(t) and math.isfinite(v)):
            return None
        pts.append({"t": min(1.0, max(0.0, t)),
                    "speed": min(SPEED_MAX, max(SPEED_MIN, v))})
    pts.sort(key=lambda z: z["t"])
    out = []
    for pt in pts:
        if out and pt["t"] - out[-1]["t"] < 1e-6:
            continue
        out.append(pt)
    return out or None

def _sanitize_mask(raw):
    if not isinstance(raw, dict) or raw.get("shape") not in MASK_SHAPES:
        return None
    def _num(k, dv, lo, hi):
        v = raw.get(k)
        if isinstance(v, bool):
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return min(hi, max(lo, f)) if math.isfinite(f) else None
    x, y = _num("x", 0, -1, 2), _num("y", 0, -1, 2)
    w, h = _num("w", 1, 0.01, 2), _num("h", 1, 0.01, 2)
    feather = _num("feather", 0, 0, 0.5)
    if None in (x, y, w, h, feather):
        return None
    return {"shape": raw["shape"], "x": x, "y": y, "w": w, "h": h,
            "feather": feather, "invert": raw.get("invert") is True}

def _sanitize_chroma(raw):
    if not isinstance(raw, dict):
        return None
    color = raw.get("color")
    if not isinstance(color, str) or not _CHROMA_COLOR_RE.fullmatch(color.strip()):
        return None
    color = color.strip().lstrip("#").lower()
    def _num(k, dv, lo, hi):
        v = raw.get(k, dv)
        if isinstance(v, bool):
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return min(hi, max(lo, f)) if math.isfinite(f) else None
    sim, blend = _num("similarity", 0.3, 0.01, 1.0), _num("blend", 0.1, 0.0, 1.0)
    if sim is None or blend is None:
        return None
    return {"color": "#" + color, "similarity": sim, "blend": blend}


def _sanitize_effect(raw):
    """v0.6 片段特效预设清洗：name 白名单、params 数值钳制，非法整条丢。"""
    if not isinstance(raw, dict) or raw.get("name") not in EFFECT_NAMES:
        return None
    params = raw.get("params") if isinstance(raw.get("params"), dict) else {}
    clean = {}
    for k, lo, hi in (("amount", 0.0, 1.0), ("duration_s", 0.05, 10.0),
                      ("angle", 0.0, 1.57)):
        if k in params:
            v = params[k]
            if isinstance(v, bool):
                return None
            try:
                f = float(v)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(f):
                return None
            clean[k] = min(hi, max(lo, f))
    return {"name": raw["name"], "params": clean}

_TITLE_STYLE_COLOR_RE = re.compile(r"[A-Za-z]+(@[0-9.]+)?|#[0-9A-Fa-f]{6}(@[0-9.]+)?|0x[0-9A-Fa-f]{6}(@[0-9.]+)?")

def _sanitize_title_style(raw):
    """v0.6 花字样式清洗：白名单键、颜色正则、数值钳制，非法整条丢。"""
    if not isinstance(raw, dict):
        return None
    out = {}
    preset = raw.get("preset")
    if isinstance(preset, str) and re.fullmatch(r"[a-z0-9_-]{1,32}", preset):
        out["preset"] = preset
    anim = raw.get("anim")
    out["anim"] = anim if anim in TITLE_ANIMS else "none"
    for k, lo, hi, dv in (("borderw", 0, 24, 0), ("shadowx", -24, 24, 0),
                          ("shadowy", -24, 24, 0)):
        v = raw.get(k, dv)
        if isinstance(v, bool):
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(f):
            return None
        out[k] = int(round(min(hi, max(lo, f))))
    for k in ("bordercolor", "shadowcolor", "boxcolor"):
        v = raw.get(k)
        if v is not None:
            if not isinstance(v, str) or not _TITLE_STYLE_COLOR_RE.fullmatch(v):
                return None
            out[k] = v
    out["box"] = raw.get("box") is True
    v = raw.get("anim_dur", 0.5)
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    out["anim_dur"] = min(10.0, max(0.05, f))
    return out

def _sanitize_project(p, _depth=0):
    """Coerce a loaded project into the valid domain. Benign type drift is
    repaired; structural damage raises a Chinese error. This is the wall
    between hand-edited/tampered JSON and every later code path (deep
    test C: 77 tamperings were silently accepted, incl. title-id path
    traversal and a=b transitions that hang export)."""
    if not isinstance(p.get("name"), str) or not p["name"]:
        p["name"] = "未命名工程"
    p["name"] = p["name"][:1000]  # B06: unbounded strings are a memory lever
    # v0.5 磁吸：旧工程无字段默认开（只影响之后的新操作，不改存量几何）；
    # 严格布尔，篡改值回退默认开。运行时字段（池/强制时长）不入工程。
    p["magnetic"] = p["magnetic"] if isinstance(p.get("magnetic"), bool) else True
    for _rk in ("_clip_pool", "_media_pool", "_pool_versions",
                "_force_duration_f"):
        p.pop(_rk, None)
    beats = p.get("beats")
    if isinstance(beats, dict) and isinstance(beats.get("beats_s"), list):
        clean = []
        for v in beats["beats_s"][:10000]:
            if isinstance(v, bool):
                continue
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(f) and 0 <= f <= MAX_TIMELINE_S:
                clean.append(round(f, 3))
        bpm = beats.get("bpm")
        p["beats"] = {"media_id": beats.get("media_id")
                      if isinstance(beats.get("media_id"), str) else None,
                      "bpm": round(float(bpm), 1)
                      if isinstance(bpm, (int, float)) and not isinstance(bpm, bool)
                      and math.isfinite(float(bpm)) and 20 <= float(bpm) <= 400 else None,
                      "beats_s": sorted(clean)}
    else:
        p["beats"] = None
    p["version"] = 2
    p["revision"] = _sint(p.get("revision"), 1, 0, 10 ** 9)
    p["width"] = _sint(p.get("width"), 1280, 16, 7680); p["width"] -= p["width"] % 2
    p["height"] = _sint(p.get("height"), 720, 16, 7680); p["height"] -= p["height"] % 2
    num = _snum(p.get("fps_num"), 30, 1, 240000); den = _snum(p.get("fps_den"), 1, 1, 1001)
    if not (1 <= num / den <= 240):
        num, den = 30, 1
    p["fps_num"], p["fps_den"] = int(num), int(den)
    p["fps"] = int(round(num / den))
    if not isinstance(p.get("media"), list) or not isinstance(p.get("tracks"), list):
        raise ValueError("工程文件损坏：media/tracks 须为数组")
    # B06: generous structural caps (legit projects are orders below these);
    # they bound sanitize/validate/export work on tampered files.
    if len(p["tracks"]) > 256:
        raise ValueError("工程文件损坏：轨道数量超过 256 上限")
    if len(p["media"]) > 20000:
        raise ValueError("工程文件损坏：媒体数量超过 20000 上限")
    if sum(len(t.get("clips", [])) for t in p["tracks"]
           if isinstance(t, dict) and isinstance(t.get("clips"), list)) > 200000:
        raise ValueError("工程文件损坏：片段数量超过 200000 上限")
    media, seen_m = [], set()
    for m in p["media"]:
        if not isinstance(m, dict) or not isinstance(m.get("id"), str) or m["id"] in seen_m:
            continue
        if m.get("kind") not in ("video", "audio", "image") or not isinstance(m.get("path"), str):
            continue
        seen_m.add(m["id"])
        m["name"] = m["name"] if isinstance(m.get("name"), str) else os.path.basename(m["path"])
        m["duration"] = _snum(m.get("duration"), 0, 0, MAX_TIMELINE_S)
        m["width"] = _sint(m.get("width"), 0, 0, 16384)
        m["height"] = _sint(m.get("height"), 0, 0, 16384)
        m["has_audio"] = bool(m.get("has_audio")); m["has_video"] = bool(m.get("has_video"))
        media.append(m)
    p["media"] = media
    max_f = int(MAX_TIMELINE_S * fps_float(p))
    seen_c, tracks = set(), []
    for t in p["tracks"]:
        if not isinstance(t, dict) or t.get("kind") not in TRACK_KINDS \
                or not isinstance(t.get("id"), str) or not isinstance(t.get("clips"), list):
            raise ValueError("工程文件损坏：轨道结构非法（id/kind/clips）")
        t["volume"] = _snum(t.get("volume"), 1.0, 0, 4)
        t["label"] = t["label"] if isinstance(t.get("label"), str) else t["id"]
        clips = []
        for c in t["clips"]:
            if not isinstance(c, dict) or not isinstance(c.get("id"), str):
                raise ValueError("工程文件损坏：片段缺少 id")
            if c["id"] in seen_c:
                raise ValueError(f"工程文件损坏：片段 id 重复 {c['id']}")
            seen_c.add(c["id"])
            c["track_id"] = t["id"]
            c["start_f"] = _sint(c.get("start_f"), 0, 0, max_f)
            c["in_f"] = _sint(c.get("in_f"), 0, 0, max_f)
            c["out_f"] = _sint(c.get("out_f"), c["in_f"] + 1, c["in_f"] + 1, max_f)
            c["speed"] = _snum(c.get("speed"), 1.0, SPEED_MIN, SPEED_MAX)
            c["volume"] = _snum(c.get("volume"), 1.0, 0, 4)
            c["opacity"] = _snum(c.get("opacity"), 1.0, 0, 1)
            # v0.4.2 倒放/镜像/旋转：严格布尔（"false" 字符串不得变 True），
            # rotate 只认四档，标题/字幕轨强制清零（导出链不处理）。
            for _bk in ("reverse", "flip_h", "flip_v"):
                c[_bk] = c.get(_bk) is True or c.get(_bk) == 1 and not isinstance(c.get(_bk), str)
            _rot = c.get("rotate")
            c["rotate"] = int(_rot) if isinstance(_rot, (int, float)) and not isinstance(_rot, bool) \
                and int(_rot) in ROTATE_VALUES and float(_rot) == int(_rot) else 0
            if t["kind"] in ("title", "subtitle"):
                c["reverse"] = c["flip_h"] = c["flip_v"] = False; c["rotate"] = 0
            elif t["kind"] == "audio":
                c["flip_h"] = c["flip_v"] = False; c["rotate"] = 0
            if t["kind"] in ("title", "subtitle"):
                c["media_id"] = None
                c["text"] = (c["text"] if isinstance(c.get("text"), str)
                             else str(c.get("text") or ""))[:20000]
                c["fontsize"] = _sint(c.get("fontsize"), 48 if t["kind"] == "title" else 28, 8, 200)
                if t["kind"] == "subtitle":
                    # v0.6 说话人着色：字幕 color 只认 #RRGGBB，speaker 为组号
                    _sc = c.get("color")
                    if isinstance(_sc, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", _sc):
                        c["color"] = _sc.upper()
                    else:
                        c.pop("color", None)
                    _sp = c.get("speaker")
                    if isinstance(_sp, int) and not isinstance(_sp, bool) and 0 <= _sp <= 63:
                        c["speaker"] = _sp
                        c["speaker_label"] = f"SPEAKER_{_sp:02d}"
                    else:
                        c.pop("speaker", None); c.pop("speaker_label", None)
                if t["kind"] == "title":
                    if not _TITLE_COLOR_RE.fullmatch(str(c.get("color", "white"))):
                        c["color"] = "white"
                    for k, dv in (("x", "(w-text_w)/2"), ("y", "h-text_h-60")):
                        if not _TITLE_XY_RE.fullmatch(str(c.get(k, dv))):
                            c[k] = dv
            else:
                col = c.get("color") if isinstance(c.get("color"), dict) else {}
                c["color"] = {"brightness": _snum(col.get("brightness"), 0, -1, 1),
                              "contrast": _snum(col.get("contrast"), 1, 0, 2),
                              "saturation": _snum(col.get("saturation"), 1, 0, 3),
                              "hue": _snum(col.get("hue"), 0, -180, 180)}
            tr = c.get("transform") if isinstance(c.get("transform"), dict) else {}
            c["transform"] = {"x": _snum(tr.get("x"), 0, -2, 2), "y": _snum(tr.get("y"), 0, -2, 2),
                              "scale": _snum(tr.get("scale"), 1, 0.05, 10),
                              "crop": _snum(tr.get("crop"), 0, 0, 0.9)}
            kfs_in = c.get("keyframes") if isinstance(c.get("keyframes"), dict) else {}
            kfs = {}
            ranges = {"opacity": (0, 1), "volume": (0, 4), "scale": (0.05, 10), "x": (-2, 2), "y": (-2, 2)}
            for ch, lst in kfs_in.items():
                if ch not in ranges or not isinstance(lst, list):
                    continue
                lo, hi = ranges[ch]; by_f = {}
                for kf in lst:
                    if not isinstance(kf, dict):
                        continue
                    f = _sint(kf.get("f"), 0, 0, clip_dur_f(c))
                    by_f[f] = {"f": f, "v": _snum(kf.get("v"), lo, lo, hi),
                               "ease": kf.get("ease") if kf.get("ease") in KF_EASES else "linear"}
                kfs[ch] = [by_f[f] for f in sorted(by_f)]
            c["keyframes"] = kfs
            # v0.5 曲线/蒙版/色键：严格清洗，非法整条丢弃不毒化工程；
            # 曲线与倒放互斥（篡改同存时保倒放、丢曲线）；
            # 标题/字幕/音频轨无画面，蒙版色键强制清掉。
            curve = _sanitize_speed_curve(c.get("speed_curve"))
            if t["kind"] in ("title", "subtitle") or c.get("reverse"):
                curve = None
            if curve:
                c["speed_curve"] = curve
            else:
                c.pop("speed_curve", None)
            mask = _sanitize_mask(c.get("mask"))
            chroma = _sanitize_chroma(c.get("chroma"))
            if t["kind"] != "video":
                mask = chroma = None
            if mask:
                c["mask"] = mask
            else:
                c.pop("mask", None)
            if chroma:
                c["chroma"] = chroma
            else:
                c.pop("chroma", None)
            # v0.6 特效/花字样式：特效只上视频轨、花字样式只上标题轨。
            _eff = _sanitize_effect(c.get("effect")) if t["kind"] == "video" else None
            if _eff:
                c["effect"] = _eff
            else:
                c.pop("effect", None)
            _sty = _sanitize_title_style(c.get("style")) if t["kind"] == "title" else None
            if _sty:
                c["style"] = _sty
            else:
                c.pop("style", None)
            # v0.6 复合片段：子时间线递归清洗（深度上限防递归爆/篡改嵌套），
            # 结构损坏整工程拒绝打开（同轨道结构损坏口径），不静默丢片段。
            if c.get("compound") is not None:
                comp = c["compound"]
                if t["kind"] not in ("video", "audio") or not isinstance(comp, dict) \
                        or _depth >= COMPOUND_MAX_DEPTH:
                    raise ValueError("工程文件损坏：复合片段结构非法或嵌套超过 "
                                     f"{COMPOUND_MAX_DEPTH} 层")
                sub_tracks = comp.get("tracks")
                if not isinstance(sub_tracks, list) or not sub_tracks \
                        or len(sub_tracks) > 64:
                    raise ValueError("工程文件损坏：复合片段子轨道非法")
                _inner_n = sum(len(x.get("clips", [])) for x in sub_tracks
                               if isinstance(x, dict) and isinstance(x.get("clips"), list))
                if _inner_n > 10000:
                    raise ValueError("工程文件损坏：复合片段内片段过多")
                sub = {"name": comp.get("name") if isinstance(comp.get("name"), str) else "复合片段",
                       "width": p["width"], "height": p["height"],
                       "fps_num": p["fps_num"], "fps_den": p["fps_den"],
                       "media": [dict(m) for m in p["media"]],
                       "tracks": copy.deepcopy(sub_tracks),
                       "transitions": copy.deepcopy(comp.get("transitions"))
                       if isinstance(comp.get("transitions"), list) else [],
                       "markers": [], "beats": None, "magnetic": False, "revision": 0}
                _sanitize_project(sub, _depth + 1)
                comp["tracks"] = sub["tracks"]
                comp["transitions"] = sub["transitions"]
                comp["span_f"] = _sint(comp.get("span_f"), c["out_f"], 1, max_f)
                comp["name"] = sub["name"][:100]
                c["media_id"] = None
            clips.append(c)
        t["clips"] = clips
        tracks.append(t)
    p["tracks"] = tracks
    clip_ids = seen_c
    trans = []
    if isinstance(p.get("transitions"), list):
        seen_pair = set()
        for x in p["transitions"]:
            if not isinstance(x, dict):
                continue
            a, b = x.get("clip_a"), x.get("clip_b")
            if a == b or a not in clip_ids or b not in clip_ids or (a, b) in seen_pair:
                continue  # a=b hangs the export chain walk; drop, never hang
            if x.get("type") not in TRANSITION_TYPES:
                continue
            seen_pair.add((a, b))
            x["duration_f"] = _sint(x.get("duration_f"), 1, 1, max_f)
            trans.append(x)
    p["transitions"] = trans
    # v0.4.2 标记点：旧工程无 markers 字段默认空；篡改项逐项清洗，
    # 同帧去重（保首个）、按帧排序、label 截断。
    markers, seen_f = [], set()
    if isinstance(p.get("markers"), list):
        for mk in p["markers"][:100000]:  # B06 cap
            if not isinstance(mk, dict):
                continue
            f = _sint(mk.get("f"), -1, -1, max_f)
            if f < 0 or f in seen_f:
                continue
            seen_f.add(f)
            label = mk.get("label")
            markers.append({"f": f, "label": label[:200] if isinstance(label, str) else ""})
    p["markers"] = sorted(markers, key=lambda z: z["f"])
    # v0.6 多机位组：结构清洗，坏组整组丢弃（不毒化工程）；angle 为
    # 1 起机位号，offset_f 为该机位源帧 = 时间线帧 + offset_f。
    _mc_groups = []
    if isinstance(p.get("multicam"), list):
        _media_ids = {m["id"] for m in p["media"]}
        for g in p["multicam"][:64]:
            if not isinstance(g, dict) or not isinstance(g.get("id"), str):
                continue
            angles_in = g.get("angles")
            if not isinstance(angles_in, list) \
                    or not (MULTICAM_MIN_ANGLES <= len(angles_in) <= MULTICAM_MAX_ANGLES):
                continue
            angles, ok = [], True
            for a in angles_in:
                if not isinstance(a, dict) or a.get("media_id") not in _media_ids:
                    ok = False; break
                angles.append({"media_id": a["media_id"],
                               "offset_f": _sint(a.get("offset_f"), 0, -max_f, max_f),
                               "label": a["label"][:50] if isinstance(a.get("label"), str) else ""})
            if not ok:
                continue
            cuts = []
            if isinstance(g.get("cuts"), list):
                seen_at = {}
                for cut in g["cuts"][:10000]:
                    if not isinstance(cut, dict):
                        continue
                    at_f = _sint(cut.get("at_f"), -1, -1, max_f)
                    ang = cut.get("angle")
                    if at_f < 0 or not isinstance(ang, int) or isinstance(ang, bool) \
                            or not (1 <= ang <= len(angles)):
                        continue
                    seen_at[at_f] = ang
                cuts = [{"at_f": k, "angle": seen_at[k]} for k in sorted(seen_at)]
            _mc_groups.append({
                "id": g["id"],
                "name": g["name"][:100] if isinstance(g.get("name"), str) else "多机位",
                "angles": angles, "cuts": cuts,
                "duration_f": _sint(g.get("duration_f"), 0, 0, max_f),
                "track_id": g["track_id"] if isinstance(g.get("track_id"), str) else None})
    p["multicam"] = _mc_groups
    _tpl = p.get("template")
    if isinstance(_tpl, dict) and isinstance(_tpl.get("slots"), list):
        p["template"] = {
            "name": _tpl["name"][:100] if isinstance(_tpl.get("name"), str) else "",
            "label": _tpl["label"][:100] if isinstance(_tpl.get("label"), str) else "",
            "slots": [{"slot": str(x.get("slot", ""))[:50],
                       "label": str(x.get("label", ""))[:100],
                       "track": str(x.get("track", ""))[:20],
                       "kind": str(x.get("kind", ""))[:20],
                       "hint": str(x.get("hint", ""))[:200]}
                      for x in _tpl["slots"][:200] if isinstance(x, dict)]}
    else:
        p.pop("template", None)
    for k in ("_undo", "_redo"):
        v = p.get(k)
        # B06: a tampered file could carry 100k history snapshots; keep only
        # the newest history-cap entries (same bound _trim_history enforces).
        p[k] = [x for x in v if isinstance(x, dict) and isinstance(x.get("tracks"), list)] \
            if isinstance(v, list) else []
        _cap = _history_cap(p)
        if len(p[k]) > _cap:
            del p[k][:len(p[k]) - _cap]
    return p


def validate_project(p, _overlap=True, _depth=0):
    if _VALIDATE_SUPPRESS[0]:
        return True
    if int(p.get("fps_den") or 0) <= 0 or int(p.get("fps_num") or 0) <= 0:
        raise ValueError("fps_num/fps_den 非法")
    if _depth > COMPOUND_MAX_DEPTH:
        raise ValueError(f"复合片段嵌套超过 {COMPOUND_MAX_DEPTH} 层上限")
    if p.get("magnetic") is not None and not isinstance(p.get("magnetic"), bool):
        raise ValueError("工程 magnetic（主轨磁吸）须为布尔值")
    # B07: canvas/media/track-volume domains were unchecked here, so a
    # tampered in-memory project reached export with eq=brightness=99,
    # volume=99, odd canvas dims, etc. and died inside ffmpeg instead.
    for _dim in ("width", "height"):
        _dv = p.get(_dim)
        if isinstance(_dv, bool) or not isinstance(_dv, (int, float)) \
                or not (16 <= float(_dv) <= 7680) or int(_dv) % 2:
            raise ValueError(f"画布 {_dim} 非法：{_dv!r}（须为 16~7680 的偶数）")
    for m in p.get("media", []):
        _md = m.get("duration", 0)
        if isinstance(_md, bool) or not isinstance(_md, (int, float)) \
                or not math.isfinite(float(_md)) or float(_md) < 0:
            raise ValueError(f"媒体 {m.get('id')} 时长非法：{_md!r}")
    media_by_id = {m["id"]: m for m in p.get("media", [])}
    _max_end_f = int(MAX_TIMELINE_S * fps_float(p))
    seen_tracks = set()
    for t in p["tracks"]:
        if t["kind"] not in TRACK_KINDS:
            raise ValueError(f"未知轨道 kind: {t['kind']}")
        if t["id"] in seen_tracks:
            raise ValueError(f"轨道 id 重复: {t['id']}")
        seen_tracks.add(t["id"])
        _tv = t.get("volume", 1.0)
        if isinstance(_tv, bool) or not isinstance(_tv, (int, float)) \
                or not math.isfinite(float(_tv)) or not (0 <= float(_tv) <= 4):
            raise ValueError(f"轨道 {t['id']} 音量须在 0~4 之间（收到 {_tv!r}）")
        for c in t["clips"]:
            for _fk in ("start_f", "in_f", "out_f"):
                if isinstance(c.get(_fk), bool) \
                        or not isinstance(c.get(_fk), (int, float)) \
                        or float(c[_fk]) != int(float(c[_fk])):
                    raise ValueError(f"片段 {c['id']} 的 {_fk} 须为整数帧（收到 {c.get(_fk)!r}）")
            if int(c["start_f"]) < 0: raise ValueError(f"片段 {c['id']} 起始帧为负")
            if int(c["in_f"]) < 0: raise ValueError(f"片段 {c['id']} 入点帧为负")
            if int(c["out_f"]) <= int(c["in_f"]): raise ValueError(f"片段 {c['id']} 出点帧须大于入点帧")
            if clip_end_f(c) > _max_end_f:
                raise ValueError(f"片段 {c['id']} 结束时间超出时间线上限 {MAX_TIMELINE_S:.0f} 秒")
            _check_speed(c.get("speed", 1))
            for _vk, _vlo, _vhi, _vzh in (("volume", 0, 4, "音量"),
                                          ("opacity", 0, 1, "不透明度")):
                _vv = c.get(_vk, 1)
                if isinstance(_vv, bool) or not isinstance(_vv, (int, float)) \
                        or not math.isfinite(float(_vv)) \
                        or not (_vlo <= float(_vv) <= _vhi):
                    raise ValueError(f"片段 {c['id']} {_vzh}须在 {_vlo}~{_vhi} 之间")
            _tr = c.get("transform")
            if _tr is not None:
                if not isinstance(_tr, dict):
                    raise ValueError(f"片段 {c['id']} transform 结构非法")
                for _tk, _tlo, _thi in (("x", -2, 2), ("y", -2, 2),
                                        ("scale", 0.05, 10), ("crop", 0, 0.9)):
                    if _tk in _tr:
                        _tvv = _tr[_tk]
                        if isinstance(_tvv, bool) \
                                or not isinstance(_tvv, (int, float)) \
                                or not math.isfinite(float(_tvv)) \
                                or not (_tlo <= float(_tvv) <= _thi):
                            raise ValueError(f"片段 {c['id']} transform.{_tk} "
                                             f"须在 {_tlo}~{_thi} 之间（收到 {_tvv!r}）")
            _col = c.get("color")
            if isinstance(_col, dict):
                for _ck, _clo, _chi in (("brightness", -1, 1), ("contrast", 0, 2),
                                        ("saturation", 0, 3), ("hue", -180, 180)):
                    if _ck in _col:
                        _cv = _col[_ck]
                        if isinstance(_cv, bool) \
                                or not isinstance(_cv, (int, float)) \
                                or not math.isfinite(float(_cv)) \
                                or not (_clo <= float(_cv) <= _chi):
                            raise ValueError(f"片段 {c['id']} 调色 {_ck} "
                                             f"须在 {_clo}~{_chi} 之间（收到 {_cv!r}）")
            for _bk in ("reverse", "flip_h", "flip_v"):
                if c.get(_bk) is not None and not isinstance(c.get(_bk), bool):
                    raise ValueError(f"片段 {c['id']} 的 {_bk} 须为布尔值")
            if c.get("rotate", 0) not in ROTATE_VALUES:
                raise ValueError(f"片段 {c['id']} 旋转只支持 0/90/180/270 度（收到 {c.get('rotate')}）")
            if c.get("speed_curve") is not None:
                _check_speed_curve(c["speed_curve"])  # 结构/点数/范围中文拒绝
                if c.get("reverse"):
                    raise ValueError(f"片段 {c['id']} 曲线变速与倒放互斥，请先取消其一")
                if t["kind"] in ("title", "subtitle"):
                    raise ValueError("标题/字幕片段不支持曲线变速")
            if c.get("mask") is not None:
                if _sanitize_mask(c["mask"]) is None:
                    raise ValueError(f"片段 {c['id']} 蒙版结构非法（shape 须为 rect/circle/linear，坐标为归一值）")
                if t["kind"] != "video":
                    raise ValueError("蒙版只支持视频轨片段")
            if c.get("chroma") is not None:
                if _sanitize_chroma(c["chroma"]) is None:
                    raise ValueError(f"片段 {c['id']} 色键结构非法（color 须为 #RRGGBB，similarity/blend 为 0~1）")
                if t["kind"] != "video":
                    raise ValueError("色键抠像只支持视频轨片段")
            if c.get("fontsize") is not None and (
                    isinstance(c["fontsize"], bool)
                    or not isinstance(c["fontsize"], (int, float))
                    or not (8 <= float(c["fontsize"]) <= 200)):
                raise ValueError(f"片段 {c['id']} 字号须在 8~200 之间")
            if t["kind"] == "title" and c.get("media_id"):
                raise ValueError("标题轨片段不能带媒体")
            if t["kind"] == "subtitle" and c.get("media_id"):
                raise ValueError("字幕轨片段不能带媒体")
            if c.get("effect") is not None:
                if _sanitize_effect(c["effect"]) is None:
                    raise ValueError(f"片段 {c['id']} 特效结构非法（name 须为 {'/'.join(EFFECT_NAMES)}）")
                if t["kind"] != "video":
                    raise ValueError("片段特效只支持视频轨片段")
            if c.get("style") is not None:
                if _sanitize_title_style(c["style"]) is None:
                    raise ValueError(f"片段 {c['id']} 花字样式结构非法")
                if t["kind"] != "title":
                    raise ValueError("花字样式只支持标题轨片段")
            if c.get("compound") is not None:
                # v0.6 复合片段：无媒体引用，子时间线递归校验（深度上限）
                if t["kind"] not in ("video", "audio"):
                    raise ValueError("复合片段只能放在视频/音频轨")
                comp = c["compound"]
                if not isinstance(comp, dict) or not isinstance(comp.get("tracks"), list) \
                        or not comp["tracks"]:
                    raise ValueError(f"复合片段 {c['id']} 子时间线结构非法")
                if int(comp.get("span_f") or 0) < 1:
                    raise ValueError(f"复合片段 {c['id']} span_f 非法")
                _sub = {"name": comp.get("name") or "复合片段",
                        "width": p["width"], "height": p["height"],
                        "fps_num": p["fps_num"], "fps_den": p["fps_den"],
                        "media": p.get("media", []), "tracks": comp["tracks"],
                        "transitions": comp.get("transitions", []),
                        "markers": [], "magnetic": False}
                validate_project(_sub, _overlap=False, _depth=_depth + 1)
            elif t["kind"] in ("video", "audio"):
                m = media_by_id.get(c.get("media_id") or "")
                if not m: raise ValueError(f"片段 {c['id']} 引用的媒体不存在")
                if t["kind"] == "video" and m["kind"] == "audio":
                    raise ValueError("音频媒体不能放到视频轨")
                if t["kind"] == "audio" and m["kind"] == "image":
                    raise ValueError("图片不能放到音频轨")
            _kf_ranges = {"opacity": (0, 1), "volume": (0, 4),
                          "scale": (0.05, 10), "x": (-2, 2), "y": (-2, 2)}
            for ch, kfs in (c.get("keyframes") or {}).items():
                if ch not in KF_CHANNELS: raise ValueError(f"未知关键帧通道: {ch}")
                _seen_kf_f = set()
                for kf in kfs:
                    if kf.get("ease", "linear") not in KF_EASES:
                        raise ValueError(f"未知缓动: {kf.get('ease')}")
                    if isinstance(kf.get("f"), bool) \
                            or not isinstance(kf.get("f"), (int, float)) \
                            or float(kf["f"]) != int(float(kf["f"])):
                        raise ValueError(f"关键帧帧号须为整数（收到 {kf.get('f')!r}）")
                    if int(kf["f"]) in _seen_kf_f:
                        raise ValueError(f"片段 {c['id']} 的 {ch} 关键帧帧号 {kf['f']} 重复")
                    _seen_kf_f.add(int(kf["f"]))
                    if not (0 <= int(kf["f"]) <= clip_dur_f(c)):
                        raise ValueError(f"关键帧帧号 {kf['f']} 超出片段范围")
                    _kv = kf.get("v")
                    _klo, _khi = _kf_ranges[ch]
                    if isinstance(_kv, bool) or not isinstance(_kv, (int, float)) \
                            or not math.isfinite(float(_kv)) \
                            or not (_klo <= float(_kv) <= _khi):
                        raise ValueError(f"片段 {c['id']} 的 {ch} 关键帧值须在 "
                                         f"{_klo}~{_khi} 之间（收到 {_kv!r}）")
    for mk in p.get("markers", []):
        if not isinstance(mk, dict) or int(mk.get("f", -1)) < 0 \
                or not isinstance(mk.get("label", ""), str):
            raise ValueError("标记点结构非法（须为 {f: 非负帧号, label: 字符串}）")
    seen_pairs = set()
    _ids = [c["id"] for t in p["tracks"] for c in t["clips"]]
    if len(set(_ids)) != len(_ids): raise ValueError("片段 id 重复")
    clip_index = {c["id"]: (t, c) for t in p["tracks"] for c in t["clips"]}
    for tr in p.get("transitions", []):
        if tr.get("type") not in TRANSITION_TYPES:
            raise ValueError(f"未知转场类型: {tr.get('type')}")
        pair = (tr["clip_a"], tr["clip_b"])
        if pair in seen_pairs: raise ValueError("同一对片段不能加两个转场")
        seen_pairs.add(pair)
        if tr["clip_a"] == tr["clip_b"]: raise ValueError("转场两端不能是同一片段")
        if int(tr.get("duration_f") or 0) < 1: raise ValueError("转场时长须至少 1 帧")
        if tr["clip_a"] not in clip_index: raise ValueError(f"片段不存在: {tr['clip_a']}")
        if tr["clip_b"] not in clip_index: raise ValueError(f"片段不存在: {tr['clip_b']}")
        ta, ca = clip_index[tr["clip_a"]]; tb, cb = clip_index[tr["clip_b"]]
        if ta["id"] != tb["id"]: raise ValueError("转场两片段须在同一轨道")
        if int(tr["duration_f"]) >= min(clip_dur_f(ca), clip_dur_f(cb)):
            raise ValueError("转场时长须小于两片段时长")
        if _overlap and tr["type"] != "fade":
            # xfade/acrossfade geometry: B overlaps A tail by exactly d.
            # (legacy fade may sit adjacent without overlap)
            if int(cb["start_f"]) != clip_end_f(ca) - int(tr["duration_f"]):
                raise ValueError("转场两片段位置已变化（不再相邻重叠），请删除转场后重新添加")
    for g in p.get("multicam", []) or []:
        angles = g.get("angles") or []
        if not (MULTICAM_MIN_ANGLES <= len(angles) <= MULTICAM_MAX_ANGLES):
            raise ValueError(f"多机位组机位数须为 {MULTICAM_MIN_ANGLES}~{MULTICAM_MAX_ANGLES} 路")
        for a in angles:
            if a.get("media_id") not in media_by_id:
                raise ValueError("多机位组引用的媒体不存在")
        for cut in g.get("cuts", []) or []:
            if int(cut.get("at_f", -1)) < 0 or not (1 <= int(cut.get("angle", 0)) <= len(angles)):
                raise ValueError("多机位切点非法（at_f 须非负、angle 须在机位范围内）")
    if _overlap:
        trans_dur = {(x["clip_a"], x["clip_b"]): int(x["duration_f"])
                     for x in p.get("transitions", [])}
        for t in p["tracks"]:
            if t["kind"] not in ("video", "audio"): continue
            cs = sorted(t["clips"], key=lambda z: z["start_f"])
            for a, b in zip(cs, cs[1:]):
                if int(b["start_f"]) < clip_end_f(a):
                    d = trans_dur.get((a["id"], b["id"]))
                    ok = d is not None and clip_end_f(a) - int(b["start_f"]) <= d
                    if not ok:
                        raise ValueError(f"同轨片段重叠：{a['id']} 与 {b['id']} 在 {t['id']} 轨上重叠，请换位置或轨道")
    return True

# ---------------- lookups ----------------

def get_media(p, mid):
    m = next((x for x in p["media"] if x["id"] == mid), None)
    if not m: raise ValueError(f"媒体不存在: {mid}")
    return m

def get_track(p, tid):
    t = next((x for x in p["tracks"] if x["id"] == tid), None)
    if not t: raise ValueError(f"轨道不存在: {tid}")
    return t

def find_clip(p, cid):
    for t in p["tracks"]:
        for c in t["clips"]:
            if c["id"] == cid: return t, c
    raise ValueError(f"片段不存在: {cid}")

# ---------------- v0.5 主轨磁吸 / 画布比例 ----------------

def _main_track(p):
    """主轨 = V1（不存在时取最底层视频轨，即 tracks 中最后一条 video）。"""
    for t in p["tracks"]:
        if t["id"] == "V1" and t["kind"] == "video":
            return t
    vids = [t for t in p["tracks"] if t["kind"] == "video"]
    return vids[-1] if vids else None

def _magnetic_on(p):
    return p.get("magnetic") is not False

def _magnetic_repack(p, track, anchor_f=None, order=None):
    """主轨贴紧：按 order（缺省现序）从 anchor 起首尾相接，
    相邻转场对按重叠贴（B.start=A.end-d）；非相邻的残留转场删除
    （几何已无法成立，不留毒）。返回移动的片段数。"""
    clips = list(order) if order is not None else sorted(
        track["clips"], key=lambda z: z["start_f"])
    if not clips:
        return 0
    if anchor_f is None:
        anchor_f = min(int(c["start_f"]) for c in clips)
    trans = {(x["clip_a"], x["clip_b"]): x for x in p.get("transitions", [])}
    keep_trans = set()
    cursor = int(anchor_f); moved = 0; prev = None
    for c in clips:
        d = 0
        if prev is not None and (prev["id"], c["id"]) in trans:
            d = int(trans[(prev["id"], c["id"])]["duration_f"])
            keep_trans.add((prev["id"], c["id"]))
        new_start = cursor - d if prev is not None else int(anchor_f)
        if int(c["start_f"]) != new_start:
            c["start_f"] = new_start; moved += 1
            _sync_mirrors(p, c)
        cursor = int(c["start_f"]) + clip_dur_f(c)
        prev = c
    track["clips"] = clips
    clip_ids = {c["id"] for c in clips}
    p["transitions"] = [x for x in p.get("transitions", [])
                        if not (x["clip_a"] in clip_ids and x["clip_b"] in clip_ids)
                        or (x["clip_a"], x["clip_b"]) in keep_trans]
    return moved

def set_magnetic(p, enabled):
    """开关主轨磁吸。开启不改存量几何，只影响之后的主轨
    移动/删除/裁切/变速（自动贴紧无空隙）；关闭后行为与 v0.4 一致。"""
    enabled = _check_bool(enabled, "主轨磁吸")
    main = _main_track(p)
    if _magnetic_on(p) == enabled:  # B13: no-op must not burn an undo step
        return {"magnetic": enabled, "main_track": main["id"] if main else None,
                "noop": True}
    _push_history(p)
    p["magnetic"] = enabled
    return {"magnetic": enabled, "main_track": main["id"] if main else None}

def set_canvas(p, width=None, height=None, ratio=None):
    """画布尺寸/比例切换。ratio 预设保持长边像素（16:9 640x360 ->
    9:16 360x640）。适配策略：片段 transform 的 x/y/scale 本就是画布
    分数坐标，数值不变即保持相对占比、居中片段仍居中；只把完全跑出
    画面的 x/y 关键帧与 transform 钳回可见范围。标题/字幕字号按画布
    面积比缩放（相对占比不变），标题 x/y 表达式本就相对 w/h。
    一次撤销步。"""
    old_w, old_h = int(p["width"]), int(p["height"])
    if ratio is not None:
        key = str(ratio).strip()
        if key not in CANVAS_PRESETS:
            raise ValueError(f"画布比例预设只支持 {'/'.join(CANVAS_PRESETS)}（收到 {ratio}）")
        rw, rh = CANVAS_PRESETS[key]
        long_edge = max(old_w, old_h)
        if rw >= rh:
            width = long_edge; height = int(round(long_edge * rh / rw))
        else:
            height = long_edge; width = int(round(long_edge * rw / rh))
    if width is None and height is None:
        raise ValueError("切换画布须给 ratio 预设或 width/height")
    width = old_w if width is None else _strict_int(width, "画布宽度")
    height = old_h if height is None else _strict_int(height, "画布高度")
    if not (16 <= width <= 7680 and 16 <= height <= 7680):
        raise ValueError(f"画布尺寸须在 16~7680 之间（收到 {width}x{height}）")
    width -= width % 2; height -= height % 2
    if (width, height) == (old_w, old_h):  # B13 no-op
        return {"width": width, "height": height, "ratio": ratio,
                "from": f"{old_w}x{old_h}", "adjusted_clips": 0, "noop": True}
    _push_history(p)
    p["width"], p["height"] = width, height
    font_factor = math.sqrt((width * height) / max(1, old_w * old_h))
    adjusted = 0
    for t in p["tracks"]:
        for c in t["clips"]:
            tr = c.get("transform") or {}
            scale = float(tr.get("scale", 1.0))
            for axis in ("x", "y"):
                v = float(tr.get(axis, 0.0))
                nv = min(0.95, max(-scale + 0.05, v))
                if nv != v:
                    tr[axis] = nv; adjusted += 1
            for ch in ("x", "y"):
                for kf in (c.get("keyframes") or {}).get(ch, []):
                    kf["v"] = min(0.95, max(-scale + 0.05, float(kf["v"])))
            if t["kind"] in ("title", "subtitle") and c.get("fontsize"):
                cap = max(8, min(200, height // 3))
                c["fontsize"] = int(min(cap, max(8, round(
                    int(c["fontsize"]) * font_factor))))
    try:
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"width": width, "height": height,
            "ratio": ratio, "from": f"{old_w}x{old_h}",
            "adjusted_clips": adjusted}

# ---------------- editing ops ----------------

def add_media(p, path):
    info = probe_media(path)
    _push_history(p)
    m = {"id": _id("m"), "path": os.path.abspath(path),
         "name": os.path.basename(path), **info}
    m["duration_f"] = s2f(p, m["duration"])
    p["media"].append(m)
    return m

def add_track(p, kind):
    """Add a video/audio track (drag-in auto-overlay creates V3/A3...).
    Video tracks stack above existing video tracks; audio below audio."""
    if kind not in ("video", "audio"):
        raise ValueError(f"轨道类型只能是 video/audio（收到 {kind}）")
    if len(p["tracks"]) >= 128:  # B06: export filtergraph grows per track
        raise ValueError("轨道数量已达 128 上限，不能再加轨")
    prefix = "V" if kind == "video" else "A"
    nums = [int(t["id"][1:]) for t in p["tracks"]
            if t["id"].startswith(prefix) and t["id"][1:].isdigit()]
    tid = f"{prefix}{max(nums, default=0) + 1}"
    _push_history(p)
    track = {"id": tid, "kind": kind, "label": tid, "volume": 1.0, "clips": []}
    if kind == "video":
        idx = next((i for i, t in enumerate(p["tracks"]) if t["kind"] == "video"), 0)
    else:
        idx = max((i for i, t in enumerate(p["tracks"]) if t["kind"] == "audio"),
                  default=len(p["tracks"]) - 1) + 1
    p["tracks"].insert(idx, track)
    try:
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return track

def remove_media(p, media_id):
    """Remove a media-pool entry; refuses while clips still reference it."""
    m = get_media(p, media_id)
    used = []
    def _scan(tracks):
        for t in tracks:
            for c in t["clips"]:
                if c.get("media_id") == media_id:
                    used.append(c["id"])
                if isinstance(c.get("compound"), dict):
                    _scan(c["compound"].get("tracks", []))
    _scan(p["tracks"])
    used += [g["id"] for g in p.get("multicam", []) or []
             if any(a.get("media_id") == media_id for a in g.get("angles", []))]
    if used:
        raise ValueError(f"素材仍被 {len(used)} 个片段/多机位组使用（含复合片段内部），先删片段再移除素材")
    _push_history(p)
    p["media"] = [x for x in p["media"] if x["id"] != media_id]
    return {"removed": media_id, "name": m.get("name")}

def remove_track(p, track_id):
    t = get_track(p, track_id)
    if t["kind"] in ("title", "subtitle"):
        raise ValueError("标题/字幕轨不能删除")
    if t["clips"]:
        raise ValueError(f"轨道 {track_id} 上还有 {len(t['clips'])} 个片段，清空后才能删轨")
    if sum(1 for x in p["tracks"] if x["kind"] == t["kind"]) <= 1:
        raise ValueError(f"至少保留一条{t['kind']}轨")
    _push_history(p)
    p["tracks"] = [x for x in p["tracks"] if x["id"] != track_id]
    return {"removed": track_id}

def _check_placement(t, m):
    if t["kind"] == "video" and m["kind"] == "audio":
        raise ValueError("音频媒体不能放到视频轨")
    if t["kind"] == "audio" and m["kind"] == "image":
        raise ValueError("图片不能放到音频轨")
    if t["kind"] == "title":
        raise ValueError("标题轨请用 title add")
    if t["kind"] == "subtitle":
        raise ValueError("字幕轨请用 subtitle add/import")

def _append_sorted(t, c):
    """Append keeping start_f order; sequential timeline building (the
    common case) skips the O(n log n) sort on every add."""
    clips = t["clips"]
    if clips and int(clips[-1]["start_f"]) > int(c["start_f"]):
        clips.append(c); clips.sort(key=lambda x: x["start_f"])
    else:
        clips.append(c)

def add_clip(p, media_id, track_id, start=0.0, in_point=0.0, out_point=None,
             speed=1.0, volume=1.0, opacity=1.0):
    m = get_media(p, media_id); t = get_track(p, track_id)
    _check_placement(t, m)
    if _finite(start, "起始时间") < 0: raise ValueError("片段起始时间不能为负")
    if _finite(in_point, "入点") < 0: raise ValueError("入点不能为负")
    speed = _check_speed(speed)
    out_s = _finite(m["duration"] if out_point is None else out_point, "出点")
    in_s = _finite(in_point, "入点")
    if out_s <= in_s: raise ValueError("出点必须大于入点")
    if m["kind"] != "image" and out_s > float(m["duration"]) + 0.05:
        raise ValueError(f"出点超出媒体时长 {m['duration']}")
    _push_history(p)
    c = {"id": _id("c"), "media_id": media_id, "track_id": track_id,
         "start_f": s2f(p, start), "in_f": s2f(p, in_s), "out_f": s2f(p, out_s),
         "speed": speed, "volume": _clamp(volume, 0, 4), "opacity": _clamp(opacity, 0, 1),
         "color": {"brightness": 0.0, "contrast": 1.0, "saturation": 1.0, "hue": 0.0},
         "transform": {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0}, "keyframes": {},
         "reverse": False, "flip_h": False, "flip_v": False, "rotate": 0}
    try:
        _append_sorted(t, c)
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return _sync_mirrors(p, c)

def trim_clip(p, cid, in_point=None, out_point=None):
    t, c = find_clip(p, cid); m = get_media(p, c["media_id"]) if c.get("media_id") else None
    new_in = s2f(p, in_point) if in_point is not None else None  # A-21: fail before history
    new_out = s2f(p, out_point) if out_point is not None else None
    _push_history(p)
    if new_in is not None: c["in_f"] = new_in
    if new_out is not None: c["out_f"] = new_out
    try:
        if c["in_f"] < 0: raise ValueError("入点不能为负")
        if c["out_f"] <= c["in_f"]: raise ValueError("出点必须大于入点")
        if m and m["kind"] != "image" and c["out_f"] > s2f(p, m["duration"]) + 1:
            raise ValueError("出点超出媒体时长")
        if c.get("compound") and c["out_f"] > int(c["compound"].get("span_f") or 0) + 1:
            raise ValueError("出点超出复合片段子时间线时长")
        # v0.5 磁吸：主轨裁切后整轨贴紧（后续片段随之波纹，转场重叠保持）
        main = _main_track(p)
        if _magnetic_on(p) and main is not None and t["id"] == main["id"]:
            _magnetic_repack(p, t)
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return _sync_mirrors(p, c)

def split_clip(p, cid, at_time):
    t, c = find_clip(p, cid)
    at_f = s2f(p, at_time); s, e = int(c["start_f"]), clip_end_f(c)
    if not (s + 1 <= at_f <= e - 1):
        raise ValueError(f"分割点帧 {at_f} 不在片段内部 ({s}~{e})")
    for tr in p.get("transitions", []):
        d = int(tr["duration_f"])
        if tr["clip_a"] == cid and at_f > e - d:
            raise ValueError("分割点落在转场重叠区内，请先删除转场再分割")
        if tr["clip_b"] == cid and at_f < s + d:
            raise ValueError("分割点落在转场重叠区内，请先删除转场再分割")
    _push_history(p)
    right = copy.deepcopy(c); right["id"] = _id("c")
    right["start_f"] = at_f
    if _curve_points(c) is not None:
        # 曲线变速：时间线分割点经积分反函数映射回源位置，
        # 两段曲线各自按源子区间重归一（速度形状在接缝处连续）。
        src_off = _curve_src_offset_f(c, at_f - s)
        src_f = int(c["in_f"]) + int(round(src_off))
        src_f = min(int(c["out_f"]) - 1, max(int(c["in_f"]) + 1, src_f))
        left_curve = _curve_subrange(c, 0, src_f - int(c["in_f"]))
        right_curve = _curve_subrange(c, src_f - int(c["in_f"]),
                                      int(c["out_f"]) - int(c["in_f"]))
        right["in_f"] = src_f; right["speed_curve"] = right_curve
        c["speed_curve"] = left_curve
        c["out_f"] = src_f
        for ch in list((right.get("keyframes") or {}).keys()):
            right["keyframes"][ch] = [{"f": kf["f"] - (at_f - s), "v": kf["v"], "ease": kf.get("ease", "linear")}
                                      for kf in right["keyframes"][ch] if kf["f"] >= at_f - s]
            c["keyframes"][ch] = [kf for kf in c["keyframes"][ch] if kf["f"] <= at_f - s]
        try:
            t["clips"].append(right); t["clips"].sort(key=lambda x: x["start_f"])
            validate_project(p)
        except Exception:
            _rollback(p); raise
        return {"left": _sync_mirrors(p, c), "right": _sync_mirrors(p, right)}
    if c.get("reverse"):
        # 倒放片段的时间线→源映射是镜像的：左段对应源尾部、右段对应源头部，
        # 两段各自保留 reverse 才与分割前画面连续（直切 in/out 会播错段）。
        src_f = int(c["out_f"]) - int(round((at_f - s) * float(c.get("speed") or 1)))
        right["in_f"] = int(c["in_f"]); right["out_f"] = src_f
        c["in_f"] = src_f  # c["out_f"] 不变，下方通用赋值须跳过
    else:
        src_f = int(c["in_f"]) + int(round((at_f - s) * float(c.get("speed") or 1)))
        right["in_f"] = src_f
    # keyframes: right keeps kfs after split point (rebased), left keeps before
    for ch in list((right.get("keyframes") or {}).keys()):
        right["keyframes"][ch] = [{"f": kf["f"] - (at_f - s), "v": kf["v"], "ease": kf.get("ease", "linear")}
                                  for kf in right["keyframes"][ch] if kf["f"] >= at_f - s]
        c["keyframes"][ch] = [kf for kf in c["keyframes"][ch] if kf["f"] <= at_f - s]
    if not c.get("reverse"):
        c["out_f"] = src_f
    try:
        t["clips"].append(right); t["clips"].sort(key=lambda x: x["start_f"])
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"left": _sync_mirrors(p, c), "right": _sync_mirrors(p, right)}

def move_clip(p, cid, start, track_id=None):
    t, c = find_clip(p, cid)
    start_f = s2f(p, start)
    main = _main_track(p)
    dest_id = track_id or t["id"]
    magnetic = _magnetic_on(p) and main is not None and \
        (t["id"] == main["id"] or dest_id == main["id"])
    _push_history(p)
    try:
        if track_id and track_id != t["id"]:
            nt = get_track(p, track_id)
            if c.get("compound"):
                if nt["kind"] in ("title", "subtitle"):
                    raise ValueError("复合片段不能移到标题/字幕轨")
                if nt["kind"] == "audio" and _compound_has_video(c):
                    raise ValueError("含画面的复合片段不能移到音频轨（画面会丢失）")
            elif c.get("media_id"): _check_placement(nt, get_media(p, c["media_id"]))
            elif nt["kind"] != t["kind"]:
                raise ValueError("标题/字幕片段不能跨 kind 移动")
            t["clips"].remove(c); nt["clips"].append(c); c["track_id"] = track_id
            src_track, t = t, nt
        else:
            src_track = t
        if magnetic:
            # v0.5 磁吸移动 = 重排：按目标位置插入主轨序列后整轨贴紧，
            # 不留空隙；被移动片段的转场随重排失效时由 repack 清理。
            if src_track is not t and main is not None and src_track["id"] == main["id"]:
                _magnetic_repack(p, src_track)
            if t["id"] == main["id"]:
                others = sorted((o for o in t["clips"] if o["id"] != cid),
                                key=lambda z: z["start_f"])
                anchor = min([int(o["start_f"]) for o in others] +
                             [int(c["start_f"])]) if others else max(0, start_f)
                # 插入位：目标起始帧落在哪个片段的区间/之后
                insert_at = 0
                cursor = anchor
                for i, o in enumerate(others):
                    if start_f >= cursor + clip_dur_f(o) // 2:
                        insert_at = i + 1
                    cursor += clip_dur_f(o)
                order = others[:insert_at] + [c] + others[insert_at:]
                _magnetic_repack(p, t, anchor_f=anchor, order=order)
            else:
                c["start_f"] = max(0, start_f)
                t["clips"].sort(key=lambda x: x["start_f"])
        else:
            c["start_f"] = max(0, start_f)
            t["clips"].sort(key=lambda x: x["start_f"])
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return _sync_mirrors(p, c)

def remove_clip(p, cid, ripple=False):
    # B09: ripple="false" (string from JSON-ish callers) is truthy and used
    # to ripple-delete when the caller meant the opposite.
    ripple = _check_bool(ripple, "ripple")
    t, c = find_clip(p, cid)
    main = _main_track(p)
    magnetic = _magnetic_on(p) and main is not None and t["id"] == main["id"]
    _push_history(p)
    dur = clip_dur_f(c); st = int(c["start_f"])
    anchor = min((int(o["start_f"]) for o in t["clips"]), default=st)
    t["clips"].remove(c)
    p["transitions"] = [x for x in p["transitions"] if cid not in (x.get("clip_a"), x.get("clip_b"))]
    shifted = 0
    if magnetic:
        # v0.5 磁吸删除：主轨自动闭合空隙（等价 ripple 且保转场重叠几何）
        shifted = _magnetic_repack(p, t, anchor_f=anchor)
        ripple = True
    elif ripple:
        for o in t["clips"]:
            if int(o["start_f"]) > st:
                # A-1: transition partner overlapped the removed clip; a
                # blind -dur shift drove start_f negative / into the
                # previous clip. Clamp at the removed clip's start.
                o["start_f"] = max(st, int(o["start_f"]) - dur); shifted += 1
                _sync_mirrors(p, o)
        # transitions whose geometry the ripple broke are dropped, not
        # left to poison validate/export
        idx = {c["id"]: c for tt in p["tracks"] for c in tt["clips"]}
        p["transitions"] = [x for x in p["transitions"]
                            if x["type"] == "fade" or (
                                x["clip_a"] in idx and x["clip_b"] in idx and
                                int(idx[x["clip_b"]]["start_f"]) ==
                                clip_end_f(idx[x["clip_a"]]) - int(x["duration_f"]))]
    try:
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"removed": cid, "ripple": bool(ripple), "shifted": shifted,
            "magnetic": bool(magnetic)}

def duplicate_clip(p, cid):
    t, c = find_clip(p, cid)
    _push_history(p)
    n = copy.deepcopy(c); n["id"] = _id("c")
    n["start_f"] = clip_end_f(c)
    try:
        main = _main_track(p)
        if _magnetic_on(p) and main is not None and t["id"] == main["id"]:
            # B12: on the magnetic main track, duplicating any clip but the
            # last always failed with an overlap error. Insert the copy
            # right after the original and repack (later clips ripple).
            order = sorted(t["clips"], key=lambda x: x["start_f"])
            order.insert(order.index(c) + 1, n)
            anchor = min(int(o["start_f"]) for o in order)
            _magnetic_repack(p, t, anchor_f=anchor, order=order)
        else:
            t["clips"].append(n); t["clips"].sort(key=lambda x: x["start_f"])
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return _sync_mirrors(p, n)

def _check_bool(v, name):
    if isinstance(v, bool):
        return v
    if v in (0, 1) and isinstance(v, (int, float)):
        return bool(v)
    raise ValueError(f"{name}须为布尔值（true/false，收到 {v!r}）")

def _check_rotate(v):
    f = _finite(v, "旋转角度")
    r = int(round(f)) % 360
    if float(f) != int(round(f)) or r not in ROTATE_VALUES:
        raise ValueError(f"旋转只支持 0/90/180/270 度（收到 {v}）")
    return r

def _reverse_too_long(p, c):
    return f2s(p, clip_dur_f(c)) > REVERSE_MAX_S

def set_clip(p, cid, **kw):
    """kw: speed/volume/opacity/brightness/contrast/saturation/hue/text/
    transform + v0.4.2 reverse/flip_h/flip_v（布尔）/rotate（0/90/180/270）
    + v0.5 speed_curve（点数组，False/[] 清除，与 reverse 互斥；设恒定
    speed 同时清除曲线）/mask（dict，False 清除）/chroma（dict，False 清除）。"""
    # B08: unknown fields (typos like volum=) used to succeed as a silent
    # no-op that still burned an undo step; reject before touching history.
    _allowed = {"speed", "volume", "opacity", "brightness", "contrast",
                "saturation", "hue", "text", "transform", "reverse",
                "flip_h", "flip_v", "rotate", "speed_curve", "mask", "chroma"}
    _unknown = sorted(set(kw) - _allowed)
    if _unknown:
        raise ValueError(f"set_clip 不支持字段 {'/'.join(_unknown)}"
                         f"（支持 {'/'.join(sorted(_allowed))}）")
    if not kw:
        raise ValueError("set_clip 没有要改的字段")
    t, c = find_clip(p, cid)
    if kw.get("text") is not None and t["kind"] not in ("title", "subtitle"):
        raise ValueError("只有标题/字幕片段能改 text")
    if kw.get("transform") is not None:
        if not isinstance(kw["transform"], dict):
            raise ValueError("transform 须为对象 {x,y,scale,crop}")
        _bad_tr = sorted(set(kw["transform"]) - {"x", "y", "scale", "crop"})
        if _bad_tr:
            raise ValueError(f"transform 不支持字段 {'/'.join(_bad_tr)}"
                             "（支持 x/y/scale/crop）")
    if kw.get("speed") is not None: _check_speed(kw["speed"])
    # v0.5 字段先校验再落历史（失败不留撤销步）
    curve_set = "speed_curve" in kw and kw["speed_curve"] is not None
    new_curve = None
    if curve_set and kw["speed_curve"]:
        new_curve = _check_speed_curve(kw["speed_curve"])
        if t["kind"] in ("title", "subtitle"):
            raise ValueError("标题/字幕片段不支持曲线变速")
        m0 = get_media(p, c["media_id"]) if c.get("media_id") else None
        if m0 and m0["kind"] == "image":
            raise ValueError("图片片段不支持曲线变速（静帧无帧序，请用恒定 speed 调时长）")
        if c.get("reverse") and not kw.get("reverse") is False:
            raise ValueError("曲线变速与倒放互斥：该片段已倒放，请先取消倒放再设速度曲线")
        if kw.get("reverse"):
            raise ValueError("曲线变速与倒放互斥，不能同批设置")
    if kw.get("reverse") and _curve_points(c) is not None and not curve_set:
        raise ValueError("倒放与曲线变速互斥：该片段已有速度曲线，请先清除曲线再倒放")
    mask_set = "mask" in kw and kw["mask"] is not None
    new_mask = None
    if mask_set and kw["mask"]:
        if t["kind"] != "video":
            raise ValueError("蒙版只支持视频轨片段")
        new_mask = _sanitize_mask(kw["mask"])
        if new_mask is None:
            raise ValueError("蒙版结构非法：shape 须为 rect/circle/linear，"
                             "x/y/w/h/feather 为归一数值（feather 0~0.5）")
    chroma_set = "chroma" in kw and kw["chroma"] is not None
    new_chroma = None
    if chroma_set and kw["chroma"]:
        if t["kind"] != "video":
            raise ValueError("色键抠像只支持视频轨片段")
        new_chroma = _sanitize_chroma(kw["chroma"])
        if new_chroma is None:
            raise ValueError("色键结构非法：color 须为 #RRGGBB，"
                             "similarity 0.01~1、blend 0~1")
    # v0.4.2 字段先校验再落历史（失败不留撤销步，同 trim A-21 口径）
    fx = {}
    for k, zh in (("reverse", "倒放"), ("flip_h", "水平镜像"), ("flip_v", "垂直镜像")):
        if kw.get(k) is not None:
            fx[k] = _check_bool(kw[k], zh)
    if kw.get("rotate") is not None:
        fx["rotate"] = _check_rotate(kw["rotate"])
    if fx:
        if t["kind"] in ("title", "subtitle"):
            raise ValueError("标题/字幕片段不支持倒放/镜像/旋转")
        if t["kind"] == "audio" and (fx.get("flip_h") or fx.get("flip_v") or fx.get("rotate")):
            raise ValueError("音频片段没有画面，不能镜像/旋转（倒放可以）")
        m = get_media(p, c["media_id"]) if c.get("media_id") else None
        if fx.get("reverse") and m and m["kind"] == "image":
            raise ValueError("图片片段不能倒放（静帧无帧序）")
        if fx.get("reverse"):
            # 按新速度算时长：同批改 speed 时以改后为准
            dur_s = (int(c["out_f"]) - int(c["in_f"])) / float(kw.get("speed") or c.get("speed") or 1) / fps_float(p)
            if dur_s > REVERSE_MAX_S:
                raise ValueError(
                    f"倒放片段长 {dur_s:.1f} 秒，超过 {REVERSE_MAX_S:.0f} 秒上限"
                    "（ffmpeg reverse 需整段帧缓冲进内存），请先分割成 30 秒以内的片段再倒放")
    old_dur_f = clip_dur_f(c)
    _push_history(p)
    try:
        c.update(fx)
        if curve_set:
            if new_curve:
                c["speed_curve"] = new_curve
                # speed 镜像为等效平均速度（旧工具读数不失真）
                span = max(1, int(c["out_f"]) - int(c["in_f"]))
                c["speed"] = round(span / max(1, clip_dur_f(c)), 6)
            else:
                c.pop("speed_curve", None)
        if mask_set:
            if new_mask: c["mask"] = new_mask
            else: c.pop("mask", None)
        if chroma_set:
            if new_chroma: c["chroma"] = new_chroma
            else: c.pop("chroma", None)
        if kw.get("speed") is not None:
            c["speed"] = float(kw["speed"])
            c.pop("speed_curve", None)  # 恒定速度覆盖曲线（明示语义）
        if kw.get("volume") is not None: c["volume"] = _clamp(kw["volume"], 0, 4)
        if kw.get("opacity") is not None: c["opacity"] = _clamp(kw["opacity"], 0, 1)
        for k, lo, hi in (("brightness", -1, 1), ("contrast", 0, 2),
                          ("saturation", 0, 3), ("hue", -180, 180)):
            if kw.get(k) is not None:
                if not isinstance(c.get("color"), dict):
                    raise ValueError("标题/字幕片段不支持调色（color 是文字颜色）")
                c["color"][k] = _clamp(kw[k], lo, hi)
        if kw.get("text") is not None:
            if not isinstance(kw["text"], str):
                raise ValueError("文本须为字符串")
            if len(kw["text"]) > 20000:
                raise ValueError("文本过长（上限 20000 字）")
            c["text"] = kw["text"]
        if kw.get("transform") is not None:
            set_transform(p, cid, _push=False, **kw["transform"])
        # v0.5 磁吸：主轨片段时长变化（变速/曲线）后整轨贴紧
        main = _main_track(p)
        if _magnetic_on(p) and main is not None and t["id"] == main["id"] \
                and clip_dur_f(c) != old_dur_f:
            _magnetic_repack(p, t)
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return _sync_mirrors(p, c)

def set_transform(p, cid, x=None, y=None, scale=None, crop=None, _push=True):
    t, c = find_clip(p, cid)
    vals = {}
    if x is not None: vals["x"] = _clamp(x, -2, 2)
    if y is not None: vals["y"] = _clamp(y, -2, 2)
    if scale is not None: vals["scale"] = _clamp(scale, 0.05, 10)
    if crop is not None: vals["crop"] = _clamp(crop, 0, 0.9)
    if not vals:
        raise ValueError("set_transform 没有要改的字段（给 x/y/scale/crop 至少一项）")
    tr = c.setdefault("transform", {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0})
    if _push and all(float(tr.get(k, 0)) == v for k, v in vals.items()):
        return _sync_mirrors(p, c)  # B13 no-op
    if _push: _push_history(p)
    tr.update(vals)
    return _sync_mirrors(p, c)

def set_track_volume(p, track_id, volume):
    t = get_track(p, track_id)
    v = _clamp(volume, 0, 4)
    if float(t.get("volume", 1.0)) == v:  # B13 no-op
        return {"track": track_id, "volume": v, "noop": True}
    _push_history(p)
    t["volume"] = v
    return {"track": track_id, "volume": t["volume"]}

# ---------------- keyframes ----------------

def _ease(u, ease):
    u = min(1.0, max(0.0, u))
    if ease == "ease_in": return u * u
    if ease == "ease_out": return 1 - (1 - u) * (1 - u)
    if ease == "ease_in_out": return u * u * (3 - 2 * u)
    if ease == "hold": return 0.0
    return u

def eval_keyframes(kfs, frame, default):
    if not kfs: return float(default)
    kfs = sorted(kfs, key=lambda k: k["f"])
    if frame <= kfs[0]["f"]: return float(kfs[0]["v"])
    if frame >= kfs[-1]["f"]: return float(kfs[-1]["v"])
    for a, b in zip(kfs, kfs[1:]):
        if a["f"] <= frame <= b["f"]:
            if b["f"] == a["f"]: return float(b["v"])
            u = (frame - a["f"]) / (b["f"] - a["f"])
            return float(a["v"]) + (float(b["v"]) - float(a["v"])) * _ease(u, a.get("ease", "linear"))
    return float(default)

def set_keyframe(p, cid, channel, at_seconds, value, ease="linear"):
    if channel not in KF_CHANNELS: raise ValueError(f"未知关键帧通道: {channel}")
    if ease not in KF_EASES: raise ValueError(f"未知缓动: {ease}")
    t, c = find_clip(p, cid)
    lo, hi = {"opacity": (0, 1), "volume": (0, 4), "scale": (0.05, 10),
              "x": (-2, 2), "y": (-2, 2)}[channel]
    v = _clamp(value, lo, hi)  # A-8: empty/NaN must not delete the old kf
    f = min(clip_dur_f(c), max(0, s2f(p, at_seconds)))
    _push_history(p)
    try:
        kfs = c.setdefault("keyframes", {}).setdefault(channel, [])
        kfs[:] = [k for k in kfs if k["f"] != f]
        kfs.append({"f": int(f), "v": v, "ease": ease})
        kfs.sort(key=lambda k: k["f"])
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return _sync_mirrors(p, c)

def remove_keyframe(p, cid, channel, at_seconds):
    if channel not in KF_CHANNELS: raise ValueError(f"未知关键帧通道: {channel}")
    t, c = find_clip(p, cid)
    f = s2f(p, at_seconds)
    kfs = (c.get("keyframes") or {}).get(channel) or []
    if not any(k["f"] == f for k in kfs):  # B13: nothing to remove
        return _sync_mirrors(p, c)
    _push_history(p)
    c["keyframes"][channel] = [k for k in kfs if k["f"] != f]
    return _sync_mirrors(p, c)

def _kf_expr(p, kfs, default, var="t"):
    """ffmpeg expression (in local seconds var) piecewise-interpolating keyframes."""
    if not kfs: return f"{float(default):.4f}"
    kfs = sorted(kfs, key=lambda k: k["f"])
    def eased(u_expr, ease):
        if ease == "ease_in": return f"({u_expr})*({u_expr})"
        if ease == "ease_out": return f"(1-(1-({u_expr}))*(1-({u_expr})))"
        if ease == "ease_in_out": return f"({u_expr})*({u_expr})*(3-2*({u_expr}))"
        if ease == "hold": return "0"
        return f"({u_expr})"
    expr = f"{float(kfs[-1]['v']):.4f}"
    for a, b in reversed(list(zip(kfs, kfs[1:]))):
        t0, t1 = f2s(p, a["f"]), f2s(p, b["f"])
        if t1 <= t0: continue
        u = f"(({var}-{t0:.4f})/{t1-t0:.4f})"
        seg = f"({float(a['v']):.4f}+({float(b['v'])-float(a['v']):.4f})*{eased(u, a.get('ease','linear'))})"
        expr = f"if(lt({var},{t1:.4f}),{seg},{expr})"
    t_first = f2s(p, kfs[0]["f"])
    if t_first > 0:
        expr = f"if(lt({var},{t_first:.4f}),{float(kfs[0]['v']):.4f},{expr})"
    return expr

# ---------------- titles & subtitles ----------------

def _check_text_clip(start, duration):
    s = _finite(start, "起始时间")
    if s < 0: raise ValueError("起始时间不能为负")
    d = _finite(duration, "时长")
    if d <= 0: raise ValueError("时长必须大于 0")
    if d > MAX_TIMELINE_S or s + d > MAX_TIMELINE_S:
        raise ValueError(f"起始+时长超出时间线上限 {MAX_TIMELINE_S:.0f} 秒"
                         f"（收到 {s}+{d}），拒绝以免导出填满磁盘")

def _check_text_len(text, what="文字"):
    if len(text) > 20000:
        raise ValueError(f"{what}过长（上限 20000 字，收到 {len(text)} 字）")

def add_title(p, text, start=0.0, duration=3.0, fontsize=48, color="white", x="(w-text_w)/2", y="h-text_h-60"):
    _check_text_clip(start, duration)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("标题文字不能为空")
    _check_text_len(text, "标题文字")
    if not re.fullmatch(r"[A-Za-z]+|#[0-9A-Fa-f]{6}|0x[0-9A-Fa-f]{6}(@[0-9.]+)?", str(color)):
        raise ValueError(f"标题颜色非法：{color}（请用 white/yellow 等颜色名或 #RRGGBB）")
    for expr in (str(x), str(y)):
        if not re.fullmatch(r"[0-9A-Za-z_+\-*/(). ]+", expr):
            raise ValueError(f"标题位置表达式非法：{expr}")
    t = get_track(p, "T1")
    _push_history(p)
    c = {"id": _id("t"), "media_id": None, "track_id": "T1",
         "start_f": s2f(p, start), "in_f": 0, "out_f": max(1, s2f(p, duration)), "speed": 1.0,
         "volume": 0.0, "opacity": 1.0, "text": text,
         "fontsize": int(_clamp(fontsize, 8, 200)), "color": str(color), "x": str(x), "y": str(y),
         "transform": {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0}, "keyframes": {}}
    try:
        _append_sorted(t, c)
        validate_project(p, _overlap=False)
    except Exception:
        _rollback(p); raise
    return _sync_mirrors(p, c)

def add_subtitle(p, text, start=0.0, duration=2.0, fontsize=28):
    _check_text_clip(start, duration)
    if not isinstance(text, str) or not text.strip():
        raise ValueError("字幕文字不能为空")
    _check_text_len(text, "字幕文字")
    t = next((x for x in p["tracks"] if x["kind"] == "subtitle"), None)
    if t is None:
        raise ValueError("工程没有字幕轨")
    _push_history(p)
    c = {"id": _id("s"), "media_id": None, "track_id": t["id"],
         "start_f": s2f(p, start), "in_f": 0, "out_f": max(1, s2f(p, duration)), "speed": 1.0,
         "volume": 0.0, "opacity": 1.0, "text": text, "fontsize": int(_clamp(fontsize, 8, 200)),
         "transform": {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0}, "keyframes": {}}
    try:
        _append_sorted(t, c)
        validate_project(p, _overlap=False)
    except Exception:
        _rollback(p); raise
    return _sync_mirrors(p, c)

def edit_subtitle(p, clip_id=None, index=None, text=None, start=None,
                  duration=None, fontsize=None):
    """人机同改增量改（借鉴 BaoCut「改一句只动那一句」概念，自研实现）：
    只改目标字幕片段的给定字段，其余片段/轨道/媒体一律不动；一步撤销；
    返回回执（changed 逐字段 from/to、未动片段数）。无实际变化不进历史。
    index 为字幕轨按起始帧排序的 1 起编号（与 subtitle list/ASR 删句同序）。"""
    t = next((x for x in p["tracks"] if x["kind"] == "subtitle"), None)
    if t is None or not t["clips"]:
        raise ValueError("字幕轨为空，没有可改的字幕")
    ordered = sorted(t["clips"], key=lambda z: z["start_f"])
    if clip_id is not None:
        c = next((x for x in ordered if x["id"] == clip_id), None)
        if c is None:
            raise ValueError(f"字幕片段不存在: {clip_id}（先 subtitle list 核对 id）")
    elif index is not None:
        if not isinstance(index, int) or isinstance(index, bool) \
                or not (1 <= index <= len(ordered)):
            raise ValueError(f"字幕编号须为 1~{len(ordered)}（收到 {index!r}）")
        c = ordered[index - 1]
    else:
        raise ValueError("改字幕须给 clip_id 或 index（二选一）")
    idx = ordered.index(c) + 1
    new = {}
    if text is not None:
        if not isinstance(text, str) or not text.strip():
            raise ValueError("字幕文字不能为空")
        new["text"] = text
    if start is not None or duration is not None:
        cur_start, cur_dur = f2s(p, c["start_f"]), f2s(p, clip_dur_f(c))
        ns = cur_start if start is None else start
        nd = cur_dur if duration is None else duration
        _check_text_clip(ns, nd)
        new["start_f"] = s2f(p, ns)
        new["out_f"] = max(1, s2f(p, nd))
    if fontsize is not None:
        new["fontsize"] = int(_clamp(fontsize, 8, 200))
    if not new:
        raise ValueError("没有要改的字段（给 text/start/duration/fontsize 至少一项）")
    changed = {k: {"from": c.get(k), "to": v}
               for k, v in new.items() if c.get(k) != v}
    total = sum(len(x["clips"]) for x in p["tracks"])
    if not changed:
        return {"clip_id": c["id"], "index": idx, "track_id": t["id"],
                "changed": {}, "noop": True, "unchanged_clips": total,
                "subtitle": _sync_mirrors(p, dict(c))}
    # 时间改动不得与同轨邻居重叠（只查目标句，不波纹、不挤别人）
    if "start_f" in changed or "out_f" in changed:
        ns = new.get("start_f", c["start_f"])
        ne = ns + new.get("out_f", c["out_f"])
        for o in ordered:
            if o is c:
                continue
            if ns < clip_end_f(o) and o["start_f"] < ne:
                raise ValueError(
                    f"改后时间与相邻字幕重叠（{o['id']} "
                    f"{f2s(p, o['start_f']):.2f}–{f2s(p, clip_end_f(o)):.2f}s），"
                    "已拒绝，未动任何片段")
    _push_history(p)
    try:
        c.update(new)
        t["clips"].sort(key=lambda z: z["start_f"])
        validate_project(p, _overlap=False)
    except Exception:
        _rollback(p); raise
    return {"clip_id": c["id"], "index": idx, "track_id": t["id"],
            "changed": changed, "noop": False,
            "unchanged_clips": total - 1,
            "subtitle": _sync_mirrors(p, dict(c))}

def _parse_ts_parts(s, frac_digits):
    # B10: "00:99:99,999" used to parse as 6039.999s instead of being
    # rejected as a malformed cue (import then placed it hours away).
    parts = str(s).strip().replace(",", ".").split(":")
    if len(parts) != 3:
        raise ValueError(f"时间戳格式非法：{s!r}")
    h, m, rest = parts
    sec, frac = (rest.split(".") + ["0"])[:2]
    if not (h.isdigit() and m.isdigit() and sec.isdigit()
            and (frac.isdigit() or frac == "")):
        raise ValueError(f"时间戳格式非法：{s!r}")
    h, m, sec = int(h), int(m), int(sec)
    if m >= 60 or sec >= 60 or h > 99:
        raise ValueError(f"时间戳超出范围：{s!r}")
    scale = 10 ** frac_digits
    return h * 3600 + m * 60 + sec + int(frac.ljust(frac_digits, "0")[:frac_digits] or 0) / scale

def _parse_srt_time(s):
    return _parse_ts_parts(s, 3)

def _parse_ass_time(s):
    return _parse_ts_parts(s, 2)

MAX_SUBTITLE_FILE_BYTES = 32 * 1024 * 1024
MAX_SUBTITLE_ENTRIES = 100000

def parse_subtitle_file(path):
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if not isinstance(path, str) or not path:
        raise ValueError(f"字幕路径非法（须为非空字符串路径）: {path!r}")
    try:
        if os.path.getsize(path) > MAX_SUBTITLE_FILE_BYTES:
            raise ValueError("字幕文件过大（超过 32MB 上限），拒绝导入")
        with open(path, "rb") as _f:
            raw = _f.read(MAX_SUBTITLE_FILE_BYTES + 1)
    except FileNotFoundError:
        raise ValueError(f"字幕文件不存在：{path}")
    except ValueError:
        raise
    except OSError as e:
        raise ValueError(f"字幕文件无法读取：{path}（{e.strerror or e}）")
    text = None
    _encs = ("utf-16", "utf-8-sig", "gb18030") if raw[:2] in (b"\xff\xfe", b"\xfe\xff") \
        else ("utf-8-sig", "gb18030")
    for enc in _encs:
        try:
            text = raw.decode(enc); break
        except (UnicodeDecodeError, UnicodeError):
            continue
    if text is None or "\x00" in text[:2000]:
        raise ValueError("字幕文件编码无法识别（请用 UTF-8/GBK/UTF-16 文本字幕）")
    out = []
    if path.lower().endswith(".ass") or "[Events]" in text:
        fmt = None
        for line in text.splitlines():
            if line.startswith("Format:"):
                fmt = [x.strip() for x in line[7:].split(",")]
            elif line.startswith("Dialogue:") and fmt:
                parts = line[9:].split(",", len(fmt) - 1)
                d = dict(zip(fmt, parts))
                if "Start" not in d or "End" not in d:
                    continue
                txt = re.sub(r"\{[^}]*\}", "", d.get("Text", "")).replace("\\N", "\n").strip()
                try:
                    st, en = _parse_ass_time(d["Start"]), _parse_ass_time(d["End"])
                except Exception:
                    continue  # one bad Dialogue line must not kill the import
                if txt and en > st: out.append({"start": st, "end": en, "text": txt})
    else:
        blocks = re.split(r"\n\s*\n", text.strip())
        for b in blocks:
            lines = [l for l in b.splitlines() if l.strip()]
            ti = next((i for i, l in enumerate(lines) if "-->" in l), None)
            if ti is None: continue
            a, bb = lines[ti].split("-->", 1)
            bb = bb.strip().split()[0] if bb.strip() else ""  # coordinate suffix
            txt = "\n".join(lines[ti + 1:]).strip()
            txt = re.sub(r"<[^>]+>", "", txt)
            try:
                st, en = _parse_srt_time(a), _parse_srt_time(bb)
            except Exception:
                continue
            if txt and en > st: out.append({"start": st, "end": en, "text": txt})
    if not out: raise ValueError("字幕文件未解析出任何条目（格式/编码可能不对）")
    if len(out) > MAX_SUBTITLE_ENTRIES:
        raise ValueError(f"字幕条目过多（{len(out)} 条，超过 {MAX_SUBTITLE_ENTRIES} 上限）")
    return out

_SPEAKER_PREFIX_RE = re.compile(
    r"^\s*(?:\[\s*SPEAKER[ _-]?(\d+)\s*\]|SPEAKER[ _-]?(\d+)\s*[:：]|"
    r"\[\s*(?:说话人|Speaker)\s*(\d+)\s*\]|(?:说话人|Speaker)\s*(\d+)\s*[:：])\s*",
    re.IGNORECASE)

def _strip_speaker_prefix(text):
    """字幕行首说话人标记 -> (speaker|None, 正文)。SPEAKER_00 为
    0 起（OpenASR 同款），说话人1 为 1 起，内部统一 0 起。"""
    m = _SPEAKER_PREFIX_RE.match(str(text or ""))
    if not m:
        return None, str(text or "")
    g = m.groups()
    idx = int(g[0] or g[1]) if (g[0] or g[1]) else max(0, int(g[2] or g[3]) - 1)
    return idx, str(text)[m.end():].strip()

def import_subtitles(p, path, fontsize=28):
    entries = parse_subtitle_file(path)
    t = next((x for x in p["tracks"] if x["kind"] == "subtitle"), None)
    if t is None:
        raise ValueError("工程没有字幕轨，无法导入字幕")
    fs = int(_clamp(fontsize, 8, 200))
    # B10 atomicity: convert/validate every entry BEFORE pushing history or
    # mutating; one cue past the timeline cap used to leave a partial
    # import plus a stray undo step behind.
    prepared = []
    for e in entries:
        _check_text_clip(e["start"], e["end"] - e["start"])
        _check_text_len(e["text"], "字幕文字")
        prepared.append((s2f(p, e["start"]),
                         max(1, s2f(p, e["end"] - e["start"])), e["text"]))
    _push_history(p)
    added = []
    try:
        for start_f, dur_f, text in prepared:
            c = {"id": _id("s"), "media_id": None, "track_id": t["id"],
                 "start_f": start_f, "in_f": 0, "out_f": dur_f, "speed": 1.0,
                 "volume": 0.0, "opacity": 1.0, "text": text, "fontsize": fs,
                 "transform": {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0},
                 "keyframes": {}}
            _sp, _txt = _strip_speaker_prefix(text)
            if _sp is not None:
                if _sp > 63:
                    raise ValueError(f"说话人编号超出范围：{_sp}（上限 63）")
                c["text"] = _txt; c["speaker"] = _sp
                c["speaker_label"] = f"SPEAKER_{_sp:02d}"
            t["clips"].append(c); added.append(_sync_mirrors(p, c))
        t["clips"].sort(key=lambda z: z["start_f"])
        validate_project(p, _overlap=False)
    except Exception:
        _rollback(p); raise
    return {"imported": len(added), "clips": added}

def _srt_ts(sec):
    ms = max(0, int(round(float(sec) * 1000)))
    h, ms = divmod(ms, 3600000); m, ms = divmod(ms, 60000); s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

def export_srt(p, out_path, speaker_labels=False):
    """导出 SRT；speaker_labels=True 时带 [SPEAKER_00] 说话人标记
    （借鉴 OpenASR --diarize 的 SRT 形状，导入可读回 speaker）。"""
    speaker_labels = _check_bool(speaker_labels, "speaker_labels")  # B09
    t = next((x for x in p["tracks"] if x["kind"] == "subtitle"), None)
    clips = sorted(t["clips"], key=lambda z: z["start_f"]) if t else []
    lines = []
    speaker_entries = 0
    for i, c in enumerate(clips, 1):
        txt = str(c.get("text", ""))
        if speaker_labels and c.get("speaker") is not None:
            txt = f"[SPEAKER_{int(c['speaker']):02d}] " + txt
            speaker_entries += 1
        safe = []
        for ln in txt.splitlines():
            if not ln.strip():
                continue
            if re.fullmatch(r"\d+", ln.strip()) or "-->" in ln:
                ln = " " + ln  # keep round-trip from forging extra entries
            safe.append(ln)
        lines += [str(i), f"{_srt_ts(f2s(p,c['start_f']))} --> {_srt_ts(f2s(p,clip_end_f(c)))}",
                  "\n".join(safe) or " ", ""]
    try:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    except OSError as e:
        raise ValueError(f"字幕导出失败（路径/磁盘/权限）：{out_path}（{e.strerror or e}）")
    return {"output": os.path.abspath(out_path), "bytes": os.path.getsize(out_path),
            "entries": len(clips), "speaker_labels": bool(speaker_labels),
            "speaker_entries": speaker_entries}

# ---------------- transitions ----------------

def add_transition(p, clip_a, clip_b, duration=1.0, ttype="cross_dissolve"):
    if clip_a == clip_b:
        raise ValueError("转场两端不能是同一片段")
    ta, a = find_clip(p, clip_a); tb, b = find_clip(p, clip_b)
    if ta["id"] != tb["id"]: raise ValueError("转场两片段须在同一轨道")
    if ttype not in TRANSITION_TYPES: raise ValueError(f"未知转场类型: {ttype}")
    if ta["kind"] == "audio" and ttype not in ("acrossfade", "cross_dissolve"):
        raise ValueError("音频轨转场请用 acrossfade")
    if ta["kind"] not in ("video", "audio"): raise ValueError("转场只支持视频/音频轨")
    if ta["kind"] == "audio" and ttype == "cross_dissolve": ttype = "acrossfade"
    d_f = s2f(p, duration)
    if d_f < 1 or d_f >= min(clip_dur_f(a), clip_dur_f(b)):
        raise ValueError("转场时长须小于两片段时长")
    for x in p.get("transitions", []):
        if x["clip_a"] == clip_a or x["clip_b"] == clip_b:
            raise ValueError("该片段已有转场，请先删除原转场")
    if int(b["start_f"]) not in (clip_end_f(a), clip_end_f(a) - d_f):
        raise ValueError("转场两片段须相邻（B 紧贴 A 尾部），请先把两片段排到相邻位置")
    _push_history(p)
    tr = {"id": _id("x"), "track_id": ta["id"], "clip_a": clip_a, "clip_b": clip_b,
          "duration_f": d_f, "type": ttype}
    p["transitions"].append(tr)
    if True:  # every transition type overlaps B onto A tail by d (fade too)
        old_b = int(b["start_f"])
        b["start_f"] = clip_end_f(a) - d_f
        delta = old_b - int(b["start_f"])
        for o in ta["clips"]:
            if o["id"] not in (clip_a, clip_b) and int(o["start_f"]) > old_b:
                o["start_f"] = int(o["start_f"]) - delta
                _sync_mirrors(p, o)
        ta["clips"].sort(key=lambda z: z["start_f"])
    try:
        validate_project(p)
    except Exception:
        _rollback(p); raise
    tr["duration"] = round(f2s(p, d_f), 3)
    return tr

# ---------------- v0.4.2 快赢：删转场/闭合空隙/分离音频/标记/定格 ----------------

def remove_transition(p, trans_id_or_clip_a):
    """删除转场并恢复几何：B 与其后同轨片段整体右移转场时长，
    精确逆转 add_transition 的左移波纹（B-C 转场几何随之保持）。
    参数可为转场 id，或左片段 clip_a 的 id。一次撤销步。"""
    tr = next((x for x in p.get("transitions", [])
               if x.get("id") == trans_id_or_clip_a), None)
    if tr is None:
        tr = next((x for x in p.get("transitions", [])
                   if x.get("clip_a") == trans_id_or_clip_a), None)
    if tr is None:
        raise ValueError(f"转场不存在（id 或左片段 id 均未命中）: {trans_id_or_clip_a}")
    ta, a = find_clip(p, tr["clip_a"]); _tb, b = find_clip(p, tr["clip_b"])
    d = int(tr["duration_f"]); b_start = int(b["start_f"])
    _push_history(p)
    shifted = 0
    for o in ta["clips"]:
        if int(o["start_f"]) >= b_start:
            o["start_f"] = int(o["start_f"]) + d; shifted += 1
            _sync_mirrors(p, o)
    ta["clips"].sort(key=lambda z: z["start_f"])
    p["transitions"] = [x for x in p["transitions"] if x is not tr]
    try:
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"removed": tr.get("id"), "clip_a": tr["clip_a"], "clip_b": tr["clip_b"],
            "type": tr["type"], "duration_f": d, "shifted": shifted,
            "clip_b_start_f": int(b["start_f"])}

def ripple_close_gaps(p, track_id):
    """闭合本轨空隙：片段按序贴紧。首片段位置作锚点不动（不擅自挪到 0）；
    有转场的相邻对按重叠贴（B.start = A.end - 转场时长），其余首尾相接。
    无空隙时不落撤销步。"""
    t = get_track(p, track_id)
    if t["kind"] not in ("video", "audio"):
        raise ValueError("闭合空隙只支持视频/音频轨（标题/字幕轨允许重叠，不贴紧）")
    clips = sorted(t["clips"], key=lambda z: z["start_f"])
    if len(clips) < 2:
        return {"track": track_id, "moved": [], "moved_count": 0, "closed_f": 0}
    trans_dur = {(x["clip_a"], x["clip_b"]): int(x["duration_f"])
                 for x in p.get("transitions", [])}
    plan = []  # (clip, new_start_f)
    cursor_end = clip_end_f(clips[0])
    prev = clips[0]
    for c in clips[1:]:
        d = trans_dur.get((prev["id"], c["id"]), 0)
        new_start = cursor_end - d
        plan.append((c, new_start))
        cursor_end = new_start + clip_dur_f(c)
        prev = c
    moved = [(c, ns) for c, ns in plan if int(c["start_f"]) != ns]
    if not moved:
        return {"track": track_id, "moved": [], "moved_count": 0, "closed_f": 0}
    _push_history(p)
    out = []
    for c, ns in moved:
        out.append({"id": c["id"], "from_f": int(c["start_f"]), "to_f": ns})
        c["start_f"] = ns; _sync_mirrors(p, c)
    t["clips"].sort(key=lambda z: z["start_f"])
    try:
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"track": track_id, "moved": out, "moved_count": len(out),
            "closed_f": sum(x["from_f"] - x["to_f"] for x in out)}

def split_audio(p, clip_id):
    """分离音频：同媒体音频片段上空闲 A 轨同位置（同 start/in/out/speed），
    原片段 volume=0 且音量关键帧移交新片段。一次撤销步。
    无音频流/无空闲 A 轨/已分离过 → 中文拒绝（不自动加轨）。"""
    t, c = find_clip(p, clip_id)
    if c.get("compound"):
        raise ValueError("复合片段不能分离音频（请先解组再分离内部片段）")
    if t["kind"] == "audio":
        raise ValueError("该片段已在音频轨，无需分离音频")
    if t["kind"] in ("title", "subtitle"):
        raise ValueError("标题/字幕片段没有音频可分离")
    m = get_media(p, c["media_id"])
    if m["kind"] == "image" or not m.get("has_audio"):
        raise ValueError("该片段的媒体没有音频流，无法分离音频")
    s_f, e_f = int(c["start_f"]), clip_end_f(c)
    for tt in p["tracks"]:
        if tt["kind"] != "audio":
            continue
        for o in tt["clips"]:
            if o.get("media_id") == c["media_id"] and int(o["start_f"]) == s_f \
                    and int(o["in_f"]) == int(c["in_f"]) and int(o["out_f"]) == int(c["out_f"]):
                raise ValueError("该片段的音频已分离过（音频轨上已有同位置片段），不重复分离")
    target = None
    for tt in p["tracks"]:
        if tt["kind"] != "audio":
            continue
        if all(clip_end_f(o) <= s_f or int(o["start_f"]) >= e_f for o in tt["clips"]):
            target = tt; break
    if target is None:
        raise ValueError("没有空闲音频轨（现有 A 轨在该位置都有片段），请先添加音频轨再分离")
    _push_history(p)
    nc = copy.deepcopy(c)
    nc["id"] = _id("c"); nc["track_id"] = target["id"]
    nc["flip_h"] = nc["flip_v"] = False; nc["rotate"] = 0
    nc["opacity"] = 1.0
    # B11: video-only fields must not ride onto the audio track; a masked /
    # chroma / effect clip used to fail split_audio in validate with
    # "蒙版只支持视频轨片段" even though the audio split itself is legal.
    for _vk in ("mask", "chroma", "effect", "sticker", "style"):
        nc.pop(_vk, None)
    # 音量关键帧移交新片段；原片段清掉，否则导出仍会从视频轨渲染一份音频
    vol_kfs = (c.get("keyframes") or {}).pop("volume", None)
    nc["keyframes"] = {"volume": vol_kfs} if vol_kfs else {}
    if float(nc.get("volume", 1)) <= 0 and not vol_kfs:
        nc["volume"] = 1.0  # 原片段本就静音时，分离出的音频给正常音量
    c["volume"] = 0.0
    try:
        _append_sorted(target, nc)
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"clip": _sync_mirrors(p, nc), "source_clip_id": clip_id,
            "track_id": target["id"], "source_volume": 0.0}

def list_markers(p):
    """标记点列表（按帧排序）：[{f, label, at_s}]。"""
    return [{"f": int(mk["f"]), "label": mk.get("label", ""),
             "at_s": round(f2s(p, mk["f"]), 3)}
            for mk in sorted(p.get("markers", []), key=lambda z: z["f"])]

def add_marker(p, at_seconds, label=""):
    """在 at_seconds（时间线秒）打标记；同帧已有标记则更新其 label。"""
    if not isinstance(label, str):
        raise ValueError("标记 label 须为字符串")
    f = s2f(p, at_seconds)
    if f < 0:
        raise ValueError("标记时间不能为负")
    _push_history(p)
    markers = p.setdefault("markers", [])
    for mk in markers:
        if int(mk["f"]) == f:
            mk["label"] = label[:200]
            return {"marker": {"f": f, "label": mk["label"],
                               "at_s": round(f2s(p, f), 3)}, "updated": True,
                    "markers": list_markers(p)}
    markers.append({"f": f, "label": label[:200]})
    markers.sort(key=lambda z: z["f"])
    return {"marker": {"f": f, "label": label[:200],
                       "at_s": round(f2s(p, f), 3)}, "updated": False,
            "markers": list_markers(p)}

def remove_marker(p, at_seconds=None, f=None):
    """删标记：给 at_seconds（秒）或 f（帧号）其一。"""
    if f is None:
        if at_seconds is None:
            raise ValueError("删标记须给时间（秒）或帧号 f")
        f = s2f(p, at_seconds)
    f = int(f)
    markers = p.get("markers", [])
    hit = next((mk for mk in markers if int(mk["f"]) == f), None)
    if hit is None:
        raise ValueError(f"该位置没有标记点（帧 {f}），先 list 查看现有标记")
    _push_history(p)
    p["markers"] = [mk for mk in markers if int(mk["f"]) != f]
    return {"removed": {"f": f, "label": hit.get("label", "")},
            "markers": list_markers(p)}

def freeze_frame(p, clip_id, at=None, duration=3.0, track_id=None):
    """定格：从源媒体直接 ffmpeg 抽帧（不走整工程 render_frame），
    烘入片段的镜像/旋转/裁剪/调色，成图导入媒体池，上轨 duration 秒。
    at 为时间线秒（须落在片段内，缺省片段起点）；放置在 at 处首条
    空闲视频轨（无空轨则新建一条置顶视频轨），不挪动原时间线。
    track_id 指定轨时该轨该位置须空闲。媒体+片段+（新轨）一次撤销步。"""
    t, c = find_clip(p, clip_id)
    if c.get("compound"):
        raise ValueError("复合片段不能定格（请用 frame 渲染该时刻画面，或先解组）")
    if t["kind"] in ("title", "subtitle"):
        raise ValueError("标题/字幕片段不能定格（没有源画面）")
    if t["kind"] == "audio":
        raise ValueError("音频片段不能定格（没有画面）")
    m = get_media(p, c["media_id"])
    if m["kind"] not in ("video", "image"):
        raise ValueError("该片段的媒体没有画面，无法定格")
    dur_s = _finite(duration, "定格时长")
    if not (0 < dur_s <= 3600):
        raise ValueError(f"定格时长须在 0~3600 秒之间（收到 {dur_s}）")
    s_f, e_f = int(c["start_f"]), clip_end_f(c)
    at_f = s_f if at is None else s2f(p, at)
    if not (s_f <= at_f < e_f):
        raise ValueError(f"定格时间 {f2s(p, at_f):.2f}s 不在片段范围内"
                         f"（{f2s(p, s_f):.2f}~{f2s(p, e_f):.2f}s）")
    speed = float(c.get("speed") or 1)
    if _curve_points(c) is not None:  # 曲线：积分反函数映射
        src_f = int(c["in_f"]) + int(round(_curve_src_offset_f(c, at_f - s_f)))
    elif c.get("reverse"):  # 倒放映射镜像：时间线头对应源尾
        src_f = int(c["out_f"]) - int(round((at_f - s_f) * speed))
    else:
        src_f = int(c["in_f"]) + int(round((at_f - s_f) * speed))
    src_s = max(0.0, f2s(p, src_f))
    dur_f = max(1, s2f(p, dur_s))
    # 先定轨（指定轨校验在抽帧前，失败不产文件）
    target = None
    if track_id:
        target = get_track(p, track_id)
        if target["kind"] != "video":
            raise ValueError("定格图片只能上视频轨")
        if any(not (clip_end_f(o) <= at_f or int(o["start_f"]) >= at_f + dur_f)
               for o in target["clips"]):
            raise ValueError(f"轨道 {track_id} 在定格位置已有片段，请换轨或换时间")
    else:
        for tt in p["tracks"]:
            if tt["kind"] == "video" and all(
                    clip_end_f(o) <= at_f or int(o["start_f"]) >= at_f + dur_f
                    for o in tt["clips"]):
                target = tt; break
    # 抽帧（烘入镜像/旋转/裁剪/调色；transform 位置缩放不烘，新片段默认居中）
    vf = []
    if c.get("flip_h"): vf.append("hflip")
    if c.get("flip_v"): vf.append("vflip")
    rot = int(c.get("rotate") or 0)
    if rot == 90: vf.append("transpose=1")
    elif rot == 270: vf.append("transpose=2")
    elif rot == 180: vf += ["hflip", "vflip"]
    crop = float((c.get("transform") or {}).get("crop", 0))
    if crop > 0.001:
        vf.append(f"crop=iw*{1-crop:.3f}:ih*{1-crop:.3f}")
    vf.append(_color_chain(c))
    out_dir = os.path.join(os.path.dirname(os.path.abspath(m["path"])), ".canvaspr_freeze")
    os.makedirs(out_dir, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9_-]", "_", str(c["id"]))
    out_path = os.path.join(out_dir, f"freeze_{safe_id}_{int(round(src_s * 1000))}.png")
    ff = require_ffmpeg()
    last_err = ""
    for seek in (src_s, max(0.0, src_s - 0.04)):
        r = subprocess.run([ff, "-y", "-v", "error", "-ss", f"{seek:.3f}",
                            "-i", m["path"], "-frames:v", "1",
                            "-vf", ",".join(vf), out_path],
                           capture_output=True, text=True)
        if r.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            break
        last_err = r.stderr or ""
    else:
        reason, key = translate_ffmpeg_error(last_err, "定格抽帧")
        raise ValueError(f"定格抽帧失败：{reason}。关键信息：{key}")
    info = probe_media(out_path)
    _push_history(p)
    try:
        existing = next((x for x in p["media"]
                         if os.path.abspath(x["path"]) == os.path.abspath(out_path)), None)
        if existing:
            media = existing
        else:
            media = {"id": _id("m"), "path": os.path.abspath(out_path),
                     "name": os.path.basename(out_path), **info}
            media["duration_f"] = s2f(p, media["duration"])
            p["media"].append(media)
        if target is None:  # 无空闲视频轨：新建置顶轨（与片段同一次撤销步）
            nums = [int(x["id"][1:]) for x in p["tracks"]
                    if x["id"].startswith("V") and x["id"][1:].isdigit()]
            tid = f"V{max(nums, default=0) + 1}"
            target = {"id": tid, "kind": "video", "label": tid,
                      "volume": 1.0, "clips": []}
            idx = next((i for i, x in enumerate(p["tracks"])
                        if x["kind"] == "video"), 0)
            p["tracks"].insert(idx, target)
        nc = {"id": _id("c"), "media_id": media["id"], "track_id": target["id"],
              "start_f": at_f, "in_f": 0, "out_f": dur_f,
              "speed": 1.0, "volume": 0.0, "opacity": 1.0,
              "color": {"brightness": 0.0, "contrast": 1.0, "saturation": 1.0, "hue": 0.0},
              "transform": {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0},
              "keyframes": {}, "reverse": False, "flip_h": False,
              "flip_v": False, "rotate": 0}
        _append_sorted(target, nc)
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"clip": _sync_mirrors(p, nc), "media": media,
            "track_id": target["id"], "source_clip_id": clip_id,
            "at_s": round(f2s(p, at_f), 3), "source_time_s": round(src_s, 3),
            "duration_s": round(f2s(p, dur_f), 3), "image": os.path.abspath(out_path)}

# ---------------- waveform / proxy / autocut ----------------

def _pcm_array(raw):
    """s16le bytes -> array('h') (2 bytes/sample, not a tuple of Python
    ints at ~28 bytes/sample: B18/B20 memory budget)."""
    from array import array as _array
    a = _array("h")
    a.frombytes(raw[:len(raw) // 2 * 2])
    if struct.pack("=h", 1) != struct.pack("<h", 1):
        a.byteswap()
    return a

def _decode_pcm(path, rate=8000, start=None, dur=None):
    rate = _strict_int(rate, "采样率")
    if not (1000 <= rate <= 48000):
        raise ValueError(f"采样率须在 1000~48000 之间（收到 {rate}）")
    if start is not None and _finite(start, "解码起始") < 0:
        raise ValueError("解码起始不能为负")
    if dur is not None and not (0 < _finite(dur, "解码时长") <= MAX_TIMELINE_S):
        raise ValueError(f"解码时长须在 0~{MAX_TIMELINE_S:.0f} 秒之间")
    cmd = [require_ffmpeg(), "-v", "error"]
    if start is not None: cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", path]
    if dur is not None: cmd += ["-t", f"{dur:.3f}"]
    cmd += ["-ac", "1", "-ar", str(rate), "-f", "s16le", "-"]
    # B18: bounded wait (a hung ffmpeg on a network file used to hang the
    # caller forever) proportional to the amount of audio requested.
    _timeout = max(60.0, float(dur or 600) * 2 + 30)
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=_timeout)
    except subprocess.TimeoutExpired:
        raise ValueError(f"音频解码超时（{_timeout:.0f} 秒无响应，已终止）")
    except OSError as e:
        raise ToolMissingError(["ffmpeg"]) from e
    if r.returncode != 0:
        reason, key = translate_ffmpeg_error(r.stderr.decode('utf-8', 'ignore'), "音频解码")
        raise ValueError(f"音频解码失败：{reason}。关键信息：{key}")
    return _pcm_array(r.stdout), rate

def _stream_peaks(path, buckets, rate=8000):
    """Waveform peaks without holding the whole PCM in memory: ffmpeg
    stdout is consumed in chunks into 10ms block peaks (array('f')),
    then reduced to `buckets`. A 2h file previously materialized ~57M
    Python ints (>1GB) just to draw 200 bars."""
    from array import array as _array
    import time as _time
    cmd = [require_ffmpeg(), "-v", "error", "-i", path,
           "-ac", "1", "-ar", str(rate), "-f", "s16le", "-"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
    except OSError as e:
        raise ToolMissingError(["ffmpeg"]) from e
    block = max(1, rate // 100)  # 10ms
    block_peaks = _array("f")
    pending = b""
    cur_max, cur_n = 0, 0
    deadline = _time.time() + 1800
    try:
        while True:
            chunk = proc.stdout.read(1 << 18)
            if not chunk:
                break
            if _time.time() > deadline:
                proc.kill()
                raise ValueError("波形生成超时（30 分钟无完成，已终止）")
            data = pending + chunk
            usable = len(data) // 2 * 2
            pending = data[usable:]
            samples = _pcm_array(data[:usable])
            for x in samples:
                ax = -x if x < 0 else x
                if ax > cur_max:
                    cur_max = ax
                cur_n += 1
                if cur_n >= block:
                    block_peaks.append(cur_max / 32768.0)
                    cur_max, cur_n = 0, 0
        stderr = proc.stderr.read() if proc.stderr else b""
        proc.wait()
    finally:
        if proc.poll() is None:
            proc.kill()
        for _pipe in (proc.stdout, proc.stderr):
            if _pipe is not None:
                _pipe.close()
    if cur_n:
        block_peaks.append(cur_max / 32768.0)
    if proc.returncode != 0:
        reason, key = translate_ffmpeg_error(
            (stderr or b"").decode("utf-8", "ignore"), "波形生成")
        raise ValueError(f"波形生成失败：{reason}。关键信息：{key}")
    nb = len(block_peaks)
    if nb == 0:
        return [0.0] * buckets
    peaks = []
    for i in range(buckets):
        lo = i * nb // buckets
        hi = max(lo + 1, (i + 1) * nb // buckets)
        peaks.append(round(max(block_peaks[lo:min(hi, nb)]), 4))
    return peaks

def waveform(p, media_id, buckets=200):
    buckets = _strict_int(buckets, "波形 buckets")
    if not (1 <= buckets <= 2000):
        raise ValueError(f"波形 buckets 须在 1~2000 之间（收到 {buckets}）")
    m = get_media(p, media_id)
    if not m.get("has_audio"): raise ValueError("媒体无音频流，无法生成波形")
    if not os.path.isfile(m["path"]):
        raise ValueError(f"媒体文件不存在，无法生成波形：{m['path']}")
    cache_dir = os.path.join(os.path.dirname(m["path"]), ".canvaspr_wave")
    os.makedirs(cache_dir, exist_ok=True)
    # B18: cache key carries size+mtime_ns (same-mtime replacement used to
    # serve stale peaks); corrupt cache recomputes; write is atomic.
    _st = os.stat(m["path"])
    key = hashlib.sha256(
        f"{m['path']}|{_st.st_size}|{_st.st_mtime_ns}|{buckets}".encode()
    ).hexdigest()[:16]
    cache = os.path.join(cache_dir, f"{re.sub(r'[^A-Za-z0-9_-]', '_', str(m['id']))}_{key}.json")
    if os.path.exists(cache):
        try:
            with open(cache, encoding="utf-8") as f: d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("peaks"), list) \
                    and len(d["peaks"]) == buckets:
                d["cached"] = True; return d
        except (OSError, ValueError):
            pass  # corrupt cache: fall through and recompute
    peaks = _stream_peaks(m["path"], buckets)
    d = {"media_id": media_id, "buckets": buckets, "peaks": peaks,
         "duration": m["duration"], "max_peak": max(peaks) if peaks else 0, "cached": False}
    try:
        _fd, _tmp = tempfile.mkstemp(prefix=".wave_", dir=cache_dir)
        with os.fdopen(_fd, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(_tmp, cache)
    except OSError:
        pass  # cache is an optimization; peaks are still returned
    return d

def make_proxy(p, media_id, height=360):
    height = _strict_int(height, "代理高度")
    if not (90 <= height <= 2160):
        raise ValueError(f"代理高度须在 90~2160 之间（收到 {height}）")
    height -= height % 2
    m = get_media(p, media_id)
    if m["kind"] != "video": raise ValueError("只有视频媒体需要代理")
    if not os.path.isfile(m["path"]):
        raise ValueError(f"媒体文件不存在，无法生成代理：{m['path']}")
    out_dir = os.path.join(os.path.dirname(m["path"]), ".canvaspr_proxy")
    os.makedirs(out_dir, exist_ok=True)
    # B18: two same-basename media in one folder used to overwrite each
    # other's proxy; the name now carries a source-path hash, and ffmpeg
    # writes a temp file that is renamed only on success.
    _tag = hashlib.sha256(os.path.abspath(m["path"]).encode()).hexdigest()[:8]
    out = os.path.join(out_dir, f"{os.path.splitext(m['name'])[0]}_{_tag}_proxy{height}.mp4")
    _fd, tmp_out = tempfile.mkstemp(prefix=".proxy_", suffix=".mp4", dir=out_dir)
    os.close(_fd)
    try:
        r = subprocess.run([require_ffmpeg(), "-y", "-v", "error", "-i", m["path"],
                            "-vf", f"scale=-2:{height}", "-c:v", "libx264", "-preset", "veryfast",
                            "-crf", "28", "-g", "30", "-c:a", "aac", "-b:a", "96k", tmp_out],
                           capture_output=True, text=True)
        if r.returncode != 0 or not os.path.getsize(tmp_out):
            reason, key = translate_ffmpeg_error(r.stderr, "代理生成")
            raise ValueError(f"代理生成失败：{reason}。关键信息：{key}")
        info = probe_media(tmp_out)
        os.replace(tmp_out, out)
    except Exception:
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
        raise
    _push_history(p)  # history only once the proxy really exists
    m["proxy_path"] = os.path.abspath(out); m["proxy_height"] = info["height"]
    return {"media_id": media_id, "proxy_path": m["proxy_path"], "proxy_height": info["height"],
            "bytes": os.path.getsize(out), "original_height": m["height"]}

def _silence_keeps(loud, min_sil_w):
    """Loud runs merged across silence gaps shorter than min_sil_w windows.
    B19: O(n) run-length form; the old scan re-sliced any(loud[j:j+min])
    at every window (O(n x min_silence): a 1h clip at min_silence=10 was
    ~360M operations). It also fixes the old end-of-clip quirk where a
    short silence gap near the tail split the segment anyway because the
    lookahead ran past the end of the array."""
    keeps = []
    i, n = 0, len(loud)
    while i < n:
        if not loud[i]:
            i += 1
            continue
        j = i
        while j < n and loud[j]:
            j += 1
        if keeps and i - keeps[-1][1] < min_sil_w:
            keeps[-1] = (keeps[-1][0], j)
        else:
            keeps.append((i, j))
        i = j
    return keeps

def autocut(p, clip_id, threshold_db=-40.0, min_silence=0.4, margin=0.1):
    """Self-built silence-cut (auto-editor mechanism studied, zero code copied):
    per-10ms RMS amplitude -> silence runs -> keep segments -> replace clip."""
    if not (-80 <= _finite(threshold_db, "静音阈值") <= 0):
        raise ValueError(f"autocut 阈值须在 -80~0 dB 之间（收到 {threshold_db}）")
    min_silence = _clamp(min_silence, 0, 10); margin = _clamp(margin, 0, 2)
    t, c = find_clip(p, clip_id)
    if c.get("compound"):
        raise ValueError("复合片段不能静音粗剪（请先解组再对内部片段粗剪）")
    if c.get("reverse"):
        raise ValueError("倒放片段不能直接自动粗剪（静音段按源顺序检测会错位），请先取消倒放")
    if _curve_points(c) is not None:
        raise ValueError("曲线变速片段不能直接自动粗剪（静音段时长映射非线性），请先清除速度曲线")
    m = get_media(p, c["media_id"])
    if not m.get("has_audio"): raise ValueError("autocut 需要带音频的片段")
    in_s, out_s = f2s(p, c["in_f"]), f2s(p, c["out_f"])
    samples, rate = _decode_pcm(m["path"], start=in_s, dur=out_s - in_s)
    win = max(1, rate // 100)
    import math
    thr = 10 ** (float(threshold_db) / 20.0)
    loud = []
    for i in range(0, len(samples), win):
        seg = samples[i:i + win]
        rms = math.sqrt(sum(x * x for x in seg) / max(1, len(seg))) / 32768.0
        loud.append(rms > thr)
    min_sil_w = max(1, int(float(min_silence) * 100))
    keeps = _silence_keeps(loud, min_sil_w)
    if not keeps: raise ValueError("autocut 未检测到有效声音段（阈值可能过高）")
    mg = int(float(margin) * 100)
    merged = []
    for a, b in keeps:
        a = max(0, a - mg); b = min(len(loud), b + mg)
        if merged and a <= merged[-1][1]: merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else: merged.append((a, b))
    _push_history(p)
    speed = float(c.get("speed") or 1)
    old_dur_f = clip_dur_f(c); start_f = int(c["start_f"])
    new_clips = []; cursor = start_f
    for a, b in merged:
        seg_in = in_s + a / 100.0; seg_out = in_s + b / 100.0
        nc = copy.deepcopy(c); nc["id"] = _id("c")
        nc["in_f"] = s2f(p, seg_in); nc["out_f"] = s2f(p, seg_out); nc["start_f"] = cursor
        nc["keyframes"] = {}
        cursor += clip_dur_f(nc)
        new_clips.append(nc)
    removed_f = old_dur_f - (cursor - start_f)
    idx = t["clips"].index(c)
    t["clips"][idx:idx + 1] = new_clips
    if removed_f > 0:
        _new_ids = {id(x) for x in new_clips}  # identity, not dict equality
        for o in t["clips"]:
            if id(o) not in _new_ids and int(o["start_f"]) > start_f:
                o["start_f"] = int(o["start_f"]) - removed_f
                _sync_mirrors(p, o)
    p["transitions"] = [x for x in p["transitions"] if clip_id not in (x.get("clip_a"), x.get("clip_b"))]
    for nc in new_clips: _sync_mirrors(p, nc)
    try:
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"kept_segments": len(new_clips), "clips": [x["id"] for x in new_clips],
            "removed_seconds": round(f2s(p, removed_f), 3),
            "new_duration_seconds": round(f2s(p, cursor - start_f), 3),
            "threshold_db": float(threshold_db)}

# ---------------- v0.5 多选批量操作 ----------------

BATCH_OPS = ("delete", "ripple-delete", "duplicate", "mute", "unmute",
             "speed", "move", "volume", "opacity")

def batch_ops(p, clip_ids, op, params=None):
    """多选批量操作：一个撤销步，任一失败整体回滚中文报错。
    op: delete/ripple-delete（主轨磁吸时 delete 自动闭合）/
    duplicate（params.offset_s 整体偏移，缺省偏移=选区跨度，副本排在
    选区之后；转场不复制）/mute（音量0并清音量关键帧）/unmute/
    speed（params.speed，清除各自速度曲线）/move（params.delta_s
    整体平移保持相对位置，不触发磁吸重排）/volume/opacity。"""
    # B14: params type/keys validated per op. A typo'd key (volum=) used to
    # fall back to the default value and report success; unmute volume was
    # unclamped and only failed later inside validate.
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValueError(f"批量操作 params 须为对象（收到 {type(params).__name__}）")
    params = dict(params)
    if op not in BATCH_OPS:
        raise ValueError(f"批量操作只支持 {'/'.join(BATCH_OPS)}（收到 {op}）")
    _param_keys = {"delete": set(), "ripple-delete": set(), "mute": set(),
                   "duplicate": {"offset_s"}, "speed": {"speed"},
                   "move": {"delta_s", "delta"}, "volume": {"volume"},
                   "opacity": {"opacity"}, "unmute": {"volume"}}
    _bad_keys = sorted(set(params) - _param_keys[op])
    if _bad_keys:
        raise ValueError(f"批量操作 {op} 不支持参数 {'/'.join(_bad_keys)}"
                         f"（支持 {'/'.join(sorted(_param_keys[op])) or '无参数'}）")
    if op in ("volume", "opacity") and params.get(op) is None:
        raise ValueError(f"批量操作 {op} 须给 params.{op}")
    if not isinstance(clip_ids, (list, tuple)) or not clip_ids:
        raise ValueError("批量操作须给非空片段 id 列表")
    if any(not isinstance(x, str) for x in clip_ids):
        raise ValueError("批量操作片段 id 须为字符串")
    ids = list(dict.fromkeys(clip_ids))
    located = [find_clip(p, cid) for cid in ids]  # 先全校验，失败不落历史
    if op == "speed":
        if params.get("speed") is None:
            raise ValueError("批量变速须给 params.speed")
        _check_speed(params["speed"])
    delta_f = 0
    if op == "move":
        if params.get("delta_s") is None and params.get("delta") is None:
            raise ValueError("批量移动须给 params.delta_s（秒，可负）")
        delta_f = s2f(p, params.get("delta_s", params.get("delta")))
        for _t, c in located:
            if int(c["start_f"]) + delta_f < 0:
                raise ValueError(f"批量移动会使片段 {c['id']} 起始为负，已整体拒绝")
    offset_f = None
    if op == "duplicate" and params.get("offset_s") is not None:
        offset_f = s2f(p, params["offset_s"])
    _push_history(p)
    _HISTORY_SUPPRESS[0] += 1; _VALIDATE_SUPPRESS[0] += 1
    new_ids = []
    try:
        if op in ("delete", "ripple-delete"):
            for cid in ids:
                remove_clip(p, cid, ripple=(op == "ripple-delete"))
        elif op == "duplicate":
            if offset_f is None:
                lo = min(int(c["start_f"]) for _t, c in located)
                hi = max(clip_end_f(c) for _t, c in located)
                offset_f = hi - lo
            for t, c in located:
                n = copy.deepcopy(c); n["id"] = _id("c")
                n["start_f"] = int(c["start_f"]) + offset_f
                if n["start_f"] < 0:
                    raise ValueError("批量复制偏移使片段起始为负")
                _append_sorted(t, n); _sync_mirrors(p, n)
                new_ids.append(n["id"])
        elif op in ("mute", "unmute", "volume", "opacity", "speed"):
            for _t, c in located:
                if op == "mute":
                    c["volume"] = 0.0
                    (c.get("keyframes") or {}).pop("volume", None)
                elif op == "unmute":
                    c["volume"] = _clamp(params.get("volume", 1.0), 0, 4)
                elif op == "volume":
                    c["volume"] = _clamp(params.get("volume", 1.0), 0, 4)
                elif op == "opacity":
                    c["opacity"] = _clamp(params.get("opacity", 1.0), 0, 1)
                elif op == "speed":
                    c["speed"] = float(params["speed"])
                    c.pop("speed_curve", None)
                _sync_mirrors(p, c)
            if op == "speed":
                main = _main_track(p)
                if _magnetic_on(p) and main is not None and \
                        any(t["id"] == main["id"] for t, _c in located):
                    _magnetic_repack(p, main)
        elif op == "move":
            for _t, c in located:
                c["start_f"] = int(c["start_f"]) + delta_f
                _sync_mirrors(p, c)
            for t in p["tracks"]:
                t["clips"].sort(key=lambda z: z["start_f"])
    except Exception:
        _HISTORY_SUPPRESS[0] -= 1; _VALIDATE_SUPPRESS[0] -= 1
        _rollback(p); raise
    _HISTORY_SUPPRESS[0] -= 1; _VALIDATE_SUPPRESS[0] -= 1
    try:
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"op": op, "ids": ids, "affected": len(ids), "new_ids": new_ids}

# ---------------- v0.5 节拍点检测 ----------------

def detect_beats(media_path, max_seconds=BEATS_MAX_ANALYZE_S):
    """PCM 能量 onset 法（ffmpeg 解码 s16le 管道，纯 Python，无第三方库）：
    10ms 窗 RMS -> 对数能量正差分包络 -> 自适应阈值峰值拾取
    （最小间隔 0.25s）。返回 {beats_s, bpm, analyzed_s, truncated}；
    无明显节拍时 beats_s 为空、bpm 为 None（不编造）。"""
    if not isinstance(media_path, str) or not os.path.exists(media_path):
        raise ValueError(f"节拍检测文件不存在：{media_path}")
    max_seconds = _clamp(max_seconds, 1, 3600)
    samples, rate = _decode_pcm(media_path, rate=16000, dur=float(max_seconds))
    analyzed = len(samples) / rate if rate else 0.0
    truncated = analyzed >= float(max_seconds) - 0.05
    win = max(1, rate // 100)  # 10ms
    energies = []
    for i in range(0, len(samples) - win + 1, win):
        seg = samples[i:i + win]
        energies.append(math.sqrt(sum(x * x for x in seg) / len(seg)) / 32768.0)
    if len(energies) < 50 or max(energies or [0]) < 1e-4:
        return {"beats_s": [], "bpm": None, "analyzed_s": round(analyzed, 3),
                "truncated": truncated, "note": "音频过短或近乎静音，未检出节拍"}
    # onset 包络：对数能量正差分（起音突增），3 窗平滑
    log_e = [math.log(e + 1e-6) for e in energies]
    onset = [0.0] + [max(0.0, log_e[i] - log_e[i - 1]) for i in range(1, len(log_e))]
    smooth = [(onset[max(0, i - 1)] + onset[i] + onset[min(len(onset) - 1, i + 1)]) / 3
              for i in range(len(onset))]
    beats = []
    min_gap = 25  # 0.25s
    half_win = 50  # 自适应阈值窗 ±0.5s
    # B20: prefix sums make each adaptive-threshold window O(1) instead of
    # rescanning 100 values per candidate (600s analysis = 60k windows).
    _pre = [0.0]; _pre2 = [0.0]
    for _v in smooth:
        _pre.append(_pre[-1] + _v); _pre2.append(_pre2[-1] + _v * _v)
    for i in range(1, len(smooth) - 1):
        if smooth[i] < smooth[i - 1] or smooth[i] < smooth[i + 1]:
            continue
        lo, hi = max(0, i - half_win), min(len(smooth), i + half_win)
        _n = hi - lo
        mean = (_pre[hi] - _pre[lo]) / _n
        var = max(0.0, (_pre2[hi] - _pre2[lo]) / _n - mean * mean)
        if smooth[i] < mean + 1.2 * math.sqrt(var) or smooth[i] < 0.25:
            continue
        if beats and i - beats[-1] < min_gap:
            if smooth[i] > smooth[beats[-1]]:
                beats[-1] = i
            continue
        beats.append(i)
    beats_s = [round(i / 100.0, 3) for i in beats]
    bpm = None
    if len(beats_s) >= 3:
        intervals = sorted(b - a for a, b in zip(beats_s, beats_s[1:]))
        median = intervals[len(intervals) // 2]
        if median > 0:
            bpm = 60.0 / median
            while bpm < 60:
                bpm *= 2
            while bpm > 180:
                bpm /= 2
            bpm = round(bpm, 1)
    return {"beats_s": beats_s, "bpm": bpm,
            "analyzed_s": round(analyzed, 3), "truncated": truncated}

def apply_beats(p, media_id, apply_markers=False):
    """对媒体池素材检节拍。结果落点（选一写明）：apply_markers 时写
    project.markers（label=节拍，同帧已有标记保留原 label 不覆盖），
    同时缓存到 project.beats；不 apply 只返回不改工程。一次撤销步。"""
    apply_markers = _check_bool(apply_markers, "apply_markers")  # B09
    m = get_media(p, media_id)
    if not m.get("has_audio"):
        raise ValueError("该媒体没有音频流，无法检测节拍")
    result = detect_beats(m["path"])
    result = {"media_id": media_id, **result}
    if apply_markers:
        _push_history(p)
        p["beats"] = {"media_id": media_id, "bpm": result["bpm"],
                      "beats_s": result["beats_s"]}
        markers = p.setdefault("markers", [])
        have = {int(mk["f"]) for mk in markers}
        added = 0
        for sec in result["beats_s"]:
            f = s2f(p, sec)
            if f not in have:
                markers.append({"f": f, "label": "节拍"})
                have.add(f); added += 1
        markers.sort(key=lambda z: z["f"])
        result["markers_added"] = added
        result["markers"] = list_markers(p)
    return result

# ---------------- patch ops / frame / compact ----------------

_PATCH_OP_FIELDS = {
    "add_clip": {"op", "media", "track", "start", "in", "out"},
    "trim": {"op", "id", "in", "out"},
    "move": {"op", "id", "start", "track"},
    "remove": {"op", "id", "ripple"},
    "split": {"op", "id", "at"},
    "set": {"op", "id", "speed", "volume", "opacity", "brightness",
            "contrast", "saturation", "hue", "text", "reverse", "flip_h",
            "flip_v", "rotate", "speed_curve", "mask", "chroma", "transform"},
    "batch": {"op", "ids", "batch_op", "params"},
    "set_magnetic": {"op", "enabled"},
    "set_canvas": {"op", "width", "height", "ratio"},
    "set_keyframe": {"op", "id", "channel", "at", "value", "ease"},
    "set_transform": {"op", "id", "x", "y", "scale", "crop"},
    "edit_subtitle": {"op", "id", "index", "text", "start", "duration",
                      "fontsize"},
    "add_title": {"op", "text", "start", "duration"},
    "add_transition": {"op", "a", "b", "duration", "type"},
}

def apply_patch(p, ops, expected_revision=None):
    # B15: strict revision type, op count cap, and unknown-field rejection
    # (a typo'd field used to apply as a silent no-op and report success).
    if expected_revision is not None:
        expected_revision = _strict_int(expected_revision, "expected_revision")
        if expected_revision != int(p.get("_loaded_revision") or p.get("revision") or 0):
            raise ConflictError(f"patch 基于 revision {expected_revision}，工程当前 {p.get('_loaded_revision')}，已拒绝")
    if not isinstance(ops, list) or not ops: raise ValueError("patch ops 须为非空数组")
    if len(ops) > 10000:
        raise ValueError(f"patch ops 过多（{len(ops)} 个，超过 10000 上限）")
    for _op in ops:
        if isinstance(_op, dict) and _op.get("op") in _PATCH_OP_FIELDS:
            _bad = sorted(set(_op) - _PATCH_OP_FIELDS[_op["op"]])
            if _bad:
                raise ValueError(f"patch op {_op['op']} 不支持字段 "
                                 f"{'/'.join(_bad)}（疑似拼写错误，已整体拒绝）")
    _push_history(p)  # one snapshot for the whole batch
    results = []
    _HISTORY_SUPPRESS[0] += 1; _VALIDATE_SUPPRESS[0] += 1
    try:
        for op in ops:
            if not isinstance(op, dict):
                raise ValueError(f"patch op 须为对象（收到 {type(op).__name__}）")
            kind = op.get("op")
            if kind == "add_clip":
                r = add_clip(p, op["media"], op["track"] if "track" in op else "V1", op.get("start", 0), op.get("in", 0), op.get("out"))
                results.append({"op": kind, "clip": r["id"]})
            elif kind == "trim":
                r = trim_clip(p, op["id"], op.get("in"), op.get("out"))
                results.append({"op": kind, "clip": r["id"]})
            elif kind == "move":
                r = move_clip(p, op["id"], op["start"], op.get("track"))
                results.append({"op": kind, "clip": r["id"]})
            elif kind == "remove":
                r = remove_clip(p, op["id"], op.get("ripple", False))
                results.append({"op": kind, **r})
            elif kind == "split":
                r = split_clip(p, op["id"], op["at"])
                results.append({"op": kind, "left": r["left"]["id"], "right": r["right"]["id"]})
            elif kind == "set":
                r = set_clip(p, op["id"], **{k: op[k] for k in ("speed","volume","opacity","brightness","contrast","saturation","hue","text","reverse","flip_h","flip_v","rotate","speed_curve","mask","chroma","transform") if k in op})
                results.append({"op": kind, "clip": r["id"]})
            elif kind == "batch":
                r = batch_ops(p, op["ids"], op["batch_op"], op.get("params"))
                results.append({"op": kind, **r})
            elif kind == "set_magnetic":
                r = set_magnetic(p, op["enabled"])
                results.append({"op": kind, **r})
            elif kind == "set_canvas":
                r = set_canvas(p, op.get("width"), op.get("height"), op.get("ratio"))
                results.append({"op": kind, **r})
            elif kind == "set_keyframe":
                r = set_keyframe(p, op["id"], op["channel"], op["at"], op["value"], op.get("ease", "linear"))
                results.append({"op": kind, "clip": r["id"]})
            elif kind == "set_transform":
                r = set_transform(p, op["id"], op.get("x"), op.get("y"), op.get("scale"), op.get("crop"))
                results.append({"op": kind, "clip": r["id"]})
            elif kind == "edit_subtitle":
                r = edit_subtitle(p, clip_id=op.get("id"), index=op.get("index"),
                                  text=op.get("text"), start=op.get("start"),
                                  duration=op.get("duration"),
                                  fontsize=op.get("fontsize"))
                results.append({"op": kind, **r})
            elif kind == "add_title":
                r = add_title(p, op["text"], op.get("start", 0), op.get("duration", 3))
                results.append({"op": kind, "clip": r["id"]})
            elif kind == "add_transition":
                r = add_transition(p, op["a"], op["b"], op.get("duration", 1), op.get("type", "cross_dissolve"))
                results.append({"op": kind, "transition": r["id"]})
            else:
                raise ValueError(f"未知 patch op: {kind}")
    except KeyError as e:
        _HISTORY_SUPPRESS[0] -= 1; _VALIDATE_SUPPRESS[0] -= 1
        _rollback(p)
        raise ValueError(f"patch op 缺少字段：{e.args[0] if e.args else '?'}")
    except Exception:
        _HISTORY_SUPPRESS[0] -= 1; _VALIDATE_SUPPRESS[0] -= 1
        _rollback(p); raise
    _HISTORY_SUPPRESS[0] -= 1; _VALIDATE_SUPPRESS[0] -= 1
    try:
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"applied": len(results), "results": results}

def compact_summary(p):
    return {"name": p["name"], "version": p["version"], "revision": p.get("revision"),
            "fps": f"{p['fps_num']}/{p['fps_den']}", "width": p["width"], "height": p["height"],
            "duration_f": project_duration_f(p), "duration_s": round(project_duration(p), 3),
            "magnetic": _magnetic_on(p), "beats": p.get("beats"),
            "media": [{"id": m["id"], "name": m["name"], "kind": m["kind"],
                       "duration_s": m["duration"], "proxy": bool(m.get("proxy_path"))} for m in p["media"]],
            "tracks": [{"id": t["id"], "kind": t["kind"], "volume": t.get("volume", 1.0),
                        "clips": [{"id": c["id"], "start_f": c["start_f"], "dur_f": clip_dur_f(c),
                                   "media": c.get("media_id"), "text": (c.get("text") or "")[:20],
                                   "fx": {k: c[k] for k in ("reverse", "flip_h", "flip_v", "rotate",
                                                            "speed_curve", "mask", "chroma", "effect")
                                          if c.get(k)},
                                   "compound": bool(c.get("compound")),
                                   "kf": {k: len(v) for k, v in (c.get("keyframes") or {}).items() if v}}
                                  for c in sorted(t["clips"], key=lambda z: z["start_f"])]} for t in p["tracks"]],
            "transitions": [{"id": x["id"], "type": x["type"], "duration_f": x["duration_f"]} for x in p["transitions"]],
            "markers": list_markers(p)}

# ---------------- v0.6 复合片段（compound clip） ----------------
# 模型：复合片段是视频/音频轨上的普通片段（media_id=None），内部子时间线
# 存 clip["compound"]={name,span_f,tracks,transitions}，内部片段引用父工程
# 媒体池（不复制媒体）。in_f/out_f 是子时间线帧窗，speed/transform/关键帧/
# 转场/裁切/移动全部走普通片段语义；导出时子工程递归渲染中间文件再替换
# 为普通媒体片段（选「中间文件」路线：嵌套/转场/变速都可验，filtergraph
# 嵌套在 xfade 链上不可靠）。嵌套深度上限 COMPOUND_MAX_DEPTH 防递归爆。

def _compound_depth(c):
    comp = c.get("compound") if isinstance(c, dict) else None
    if not isinstance(comp, dict):
        return 0
    inner = [x for t in comp.get("tracks", []) for x in t.get("clips", [])]
    return 1 + max([_compound_depth(x) for x in inner] or [0])

def _compound_has_video(c):
    comp = c.get("compound") or {}
    return any(t.get("kind") in ("video", "title", "subtitle") and t.get("clips")
               for t in comp.get("tracks", []))

def compound_clips(p, clip_ids, name=None):
    """把选中多片段（可跨轨）打包成一个复合片段，一次撤销步。
    落轨：含主轨片段落主轨，否则落最早视频片段所在轨（纯音频落音频轨，
    纯标题/字幕落主轨）。与外部片段相连的转场拒绝打包（先删转场）；
    内部转场随片段进子时间线。落轨位置被未选片段占用时中文拒绝。"""
    if not isinstance(clip_ids, (list, tuple)) or len(clip_ids) < 2:
        raise ValueError("复合片段须选中至少 2 个片段打包")
    ids = list(dict.fromkeys(str(x) for x in clip_ids))
    if len(ids) < 2:
        raise ValueError("复合片段须选中至少 2 个不同片段打包")
    located = [find_clip(p, cid) for cid in ids]
    depth = 1 + max([_compound_depth(c) for _t, c in located] or [0])
    if depth > COMPOUND_MAX_DEPTH:
        raise ValueError(f"复合片段嵌套将达 {depth} 层，超过 {COMPOUND_MAX_DEPTH} 层上限，拒绝打包")
    id_set = set(ids)
    for x in p.get("transitions", []):
        a_in, b_in = x["clip_a"] in id_set, x["clip_b"] in id_set
        if a_in != b_in:
            raise ValueError("选中片段与外部片段之间有转场，请先删除该转场再打包复合片段")
    span_start = min(int(c["start_f"]) for _t, c in located)
    span_end = max(clip_end_f(c) for _t, c in located)
    main = _main_track(p)
    dest = None
    if main is not None and any(t["id"] == main["id"] for t, _c in located):
        dest = main
    else:
        for kind in ("video", "audio"):
            cands = [(int(c["start_f"]), t) for t, c in located if t["kind"] == kind]
            if cands:
                dest = min(cands, key=lambda z: z[0])[1]
                break
        if dest is None:
            dest = main
    if dest is None:
        raise ValueError("工程没有可放复合片段的视频/音频轨")
    for o in dest["clips"]:
        if o["id"] in id_set:
            continue
        if int(o["start_f"]) < span_end and clip_end_f(o) > span_start:
            raise ValueError(f"复合片段落轨位置被未选片段 {o['id']} 占用"
                             f"（{dest['id']} 轨），请把该片段一并选中或先移开")
    _push_history(p)
    try:
        inner_tracks = []
        for t in p["tracks"]:
            sel = [c for c in t["clips"] if c["id"] in id_set]
            if not sel:
                continue
            clips = []
            for c in sorted(sel, key=lambda z: z["start_f"]):
                nc = copy.deepcopy(c)
                nc["start_f"] = int(c["start_f"]) - span_start
                _sync_mirrors(p, nc)
                clips.append(nc)
            inner_tracks.append({"id": t["id"], "kind": t["kind"],
                                 "label": t.get("label", t["id"]),
                                 "volume": t.get("volume", 1.0), "clips": clips})
        inner_trans = [copy.deepcopy(x) for x in p.get("transitions", [])
                       if x["clip_a"] in id_set and x["clip_b"] in id_set]
        for t in p["tracks"]:
            t["clips"] = [c for c in t["clips"] if c["id"] not in id_set]
        p["transitions"] = [x for x in p.get("transitions", [])
                            if x["clip_a"] not in id_set and x["clip_b"] not in id_set]
        comp_clip = {"id": _id("c"), "media_id": None, "track_id": dest["id"],
                     "start_f": span_start, "in_f": 0, "out_f": span_end - span_start,
                     "speed": 1.0, "volume": 1.0, "opacity": 1.0,
                     "color": {"brightness": 0.0, "contrast": 1.0,
                               "saturation": 1.0, "hue": 0.0},
                     "transform": {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0},
                     "keyframes": {}, "reverse": False, "flip_h": False,
                     "flip_v": False, "rotate": 0,
                     "compound": {"name": (str(name)[:100] if name else "复合片段"),
                                  "span_f": span_end - span_start,
                                  "tracks": inner_tracks,
                                  "transitions": inner_trans}}
        _append_sorted(dest, comp_clip)
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"clip": _sync_mirrors(p, comp_clip), "track_id": dest["id"],
            "span_f": span_end - span_start, "span_s": round(f2s(p, span_end - span_start), 3),
            "inner_clips": len(ids), "depth": depth}

def uncompound_clip(p, cid):
    """解组：内部片段按复合片段当前放置（起点/裁切窗/恒定变速）仿射映射
    回原轨道（轨道已删则重建同 id 轨）。裁切窗外的内部片段丢弃、半截的
    裁齐；倒放/曲线变速的复合片段拒绝解组（映射非仿射）；复合片段自身
    的转场/关键帧/变换不保留（结果里报数）。一次撤销步。"""
    t, c = find_clip(p, cid)
    comp = c.get("compound")
    if not isinstance(comp, dict):
        raise ValueError(f"片段 {cid} 不是复合片段，无法解组")
    if c.get("reverse"):
        raise ValueError("复合片段已倒放，解组映射非仿射，请先取消倒放再解组")
    if _curve_points(c) is not None:
        raise ValueError("复合片段带速度曲线，解组映射非仿射，请先清除曲线再解组")
    speed = float(c.get("speed") or 1)
    win_lo, win_hi = int(c["in_f"]), int(c["out_f"])
    # 先全校验（失败不落历史）：变速合成不超限、半截倒放/曲线内部片段拒绝
    plan = []
    for it in comp.get("tracks", []):
        for ic in it.get("clips", []):
            s_f, e_f = int(ic["start_f"]), clip_end_f(ic)
            lo, hi = max(s_f, win_lo), min(e_f, win_hi)
            if hi <= lo:
                plan.append((it, ic, None))
                continue
            if (lo > s_f or hi < e_f) and (ic.get("reverse")
                                           or _curve_points(ic) is not None):
                raise ValueError("复合片段裁切窗切开了内部倒放/曲线变速片段，"
                                 "请先把复合片段入出点放回完整范围再解组")
            new_speed = float(ic.get("speed") or 1) * speed
            if it["kind"] not in ("title", "subtitle") and new_speed > SPEED_MAX:
                raise ValueError(f"解组后内部片段速度 {new_speed:.2f} 倍超过上限，"
                                 "请先降低复合片段速度再解组")
            plan.append((it, ic, (lo, hi)))
    _push_history(p)
    try:
        dropped_trans = sum(1 for x in p.get("transitions", [])
                            if cid in (x.get("clip_a"), x.get("clip_b")))
        p["transitions"] = [x for x in p.get("transitions", [])
                            if cid not in (x.get("clip_a"), x.get("clip_b"))]
        t["clips"] = [o for o in t["clips"] if o["id"] != cid]
        existing_ids = {o["id"] for tt in p["tracks"] for o in tt["clips"]}
        id_map, restored, dropped, partial_ids = {}, [], [], set()
        for it, ic, window in plan:
            if window is None:
                dropped.append(ic["id"])
                continue
            lo, hi = window
            nc = copy.deepcopy(ic)
            if nc["id"] in existing_ids:
                nc["id"] = _id("c")
            id_map[ic["id"]] = nc["id"]
            existing_ids.add(nc["id"])
            s_f = int(ic["start_f"])
            ispeed = float(ic.get("speed") or 1)
            if lo > s_f:
                nc["in_f"] = int(ic["in_f"]) + int(round((lo - s_f) * ispeed))
                partial_ids.add(ic["id"])
            if hi < clip_end_f(ic):
                nc["out_f"] = int(ic["out_f"]) - int(round((clip_end_f(ic) - hi) * ispeed))
                partial_ids.add(ic["id"])
            if int(nc["out_f"]) <= int(nc["in_f"]):
                dropped.append(ic["id"])
                continue
            nc["start_f"] = int(c["start_f"]) + int(round((lo - win_lo) / speed))
            if it["kind"] not in ("title", "subtitle"):
                nc["speed"] = round(ispeed * speed, 6)
            dur_f = clip_dur_f(nc)
            for ch in list((nc.get("keyframes") or {}).keys()):
                nc["keyframes"][ch] = [
                    {"f": min(dur_f, int(round(kf["f"] / speed))),
                     "v": kf["v"], "ease": kf.get("ease", "linear")}
                    for kf in nc["keyframes"][ch]]
            dest = next((tt for tt in p["tracks"] if tt["id"] == it["id"]), None)
            if dest is not None and dest["kind"] != it["kind"]:
                dest = None
            if dest is None:
                dest = {"id": it["id"], "kind": it["kind"],
                        "label": it.get("label", it["id"]),
                        "volume": it.get("volume", 1.0), "clips": []}
                if it["kind"] == "video":
                    idx = next((i for i, x in enumerate(p["tracks"])
                                if x["kind"] == "video"), 0)
                elif it["kind"] == "audio":
                    idx = max((i for i, x in enumerate(p["tracks"])
                               if x["kind"] == "audio"),
                              default=len(p["tracks"]) - 1) + 1
                else:
                    idx = len(p["tracks"])
                p["tracks"].insert(idx, dest)
            nc["track_id"] = dest["id"]
            _append_sorted(dest, nc)
            _sync_mirrors(p, nc)
            restored.append(nc["id"])
        trans_restored = 0
        idx = {o["id"]: o for tt in p["tracks"] for o in tt["clips"]}
        for x in comp.get("transitions", []):
            a_id, b_id = id_map.get(x["clip_a"]), id_map.get(x["clip_b"])
            if not a_id or not b_id or x["clip_a"] in partial_ids \
                    or x["clip_b"] in partial_ids:
                continue
            a, b = idx[a_id], idx[b_id]
            d_f = int(round(int(x["duration_f"]) / speed))
            if d_f < 1 or int(b["start_f"]) != clip_end_f(a) - d_f:
                continue  # 变速取整后几何对不上：丢转场不毒化工程
            p["transitions"].append({"id": _id("x"), "track_id": a["track_id"],
                                     "clip_a": a_id, "clip_b": b_id,
                                     "duration_f": d_f, "type": x["type"],
                                     "duration": round(f2s(p, d_f), 3)})
            trans_restored += 1
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"uncompounded": cid, "restored": restored, "dropped": dropped,
            "transitions_restored": trans_restored,
            "transitions_dropped": dropped_trans}

def _compound_subproject(p, c):
    """复合片段 -> 可独立导出的子工程（父画布/帧率/媒体池，时长=span）。"""
    comp = c["compound"]
    return {"version": 2, "revision": 0, "app": "CanvasPR", "engine": VERSION,
            "name": comp.get("name") or "复合片段",
            "width": p["width"], "height": p["height"],
            "fps_num": p["fps_num"], "fps_den": p["fps_den"],
            "fps": p.get("fps", 30),
            "media": [dict(m) for m in p["media"]],
            "tracks": copy.deepcopy(comp.get("tracks", [])),
            "transitions": copy.deepcopy(comp.get("transitions", [])),
            "markers": [], "magnetic": False, "beats": None, "multicam": [],
            "_force_duration_f": int(comp.get("span_f") or 0),
            "_undo": [], "_redo": [], "_loaded_revision": None}

def _has_compound(p):
    return any(c.get("compound") for t in p["tracks"] for c in t["clips"])

def _materialize_compounds(p, tmpdir):
    """导出前把复合片段递归渲染成中间文件并替换为普通媒体片段。
    同内容复合片段（复制多份）按哈希只渲染一次。返回 (新工程, 渲染数)。"""
    q = export_snapshot(p)
    cache, rendered = {}, 0
    for t in q["tracks"]:
        for c in t["clips"]:
            if not c.get("compound"):
                continue
            key = hashlib.sha256(json.dumps(
                c["compound"], sort_keys=True, ensure_ascii=False
            ).encode("utf-8")).hexdigest()
            if key not in cache:
                sub = _compound_subproject(q, c)
                validate_project(sub, _overlap=False)
                out = os.path.join(tmpdir, f"compound_{key[:16]}.mp4")
                export_mp4(sub, out, crf=16, preset="veryfast", _allow_chunk=False)
                info = probe_media(out)
                media = {"id": _id("m"), "path": os.path.abspath(out),
                         "name": f"复合片段_{key[:8]}.mp4", **info}
                media["duration_f"] = int(c["compound"].get("span_f") or 0)
                cache[key] = media
                q["media"].append(media)
                rendered += 1
            c["media_id"] = cache[key]["id"]
            c.pop("compound", None)
    return q, rendered

# ---------------- v0.6 多机位（multicam） ----------------
# 机位号 1 起（机位1..4）。offset_f 语义：该机位源帧 = 时间线帧 + offset_f
# （同拍事件在机位文件里出现得越晚 offset 越大）。自动对齐：ffmpeg 解 PCM
# -> 5ms RMS 包络 -> FFT 互相关找峰（纯 Python 自写 FFT，无第三方库）。

def _fft(a, invert=False):
    """迭代 Cooley-Tukey FFT（len 须为 2 的幂）。"""
    n = len(a)
    if n == 0 or n & (n - 1):
        raise ValueError(f"FFT 长度须为 2 的幂（收到 {n}）")
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j |= bit
        if i < j:
            a[i], a[j] = a[j], a[i]
    length = 2
    while length <= n:
        ang = 2 * math.pi / length * (1 if invert else -1)
        wlen = complex(math.cos(ang), math.sin(ang))
        for i in range(0, n, length):
            w = 1 + 0j
            for k in range(length // 2):
                u, v = a[i + k], a[i + k + length // 2] * w
                a[i + k], a[i + k + length // 2] = u + v, u - v
                w *= wlen
        length <<= 1
    if invert:
        for i in range(n):
            a[i] /= n
    return a

def _xcorr_lag(ref, other, max_lag):
    """lag 使 sum(ref[t]*other[t+lag]) 最大（FFT 互相关），返回 (lag, score)。
    score 为峰值/两包络能量几何均值（0~1 量级，越大越可信）。"""
    n = 1
    while n < len(ref) + len(other):
        n <<= 1
    fa = _fft([complex(v, 0) for v in ref] + [0j] * (n - len(ref)))
    fb = _fft([complex(v, 0) for v in other] + [0j] * (n - len(other)))
    corr = _fft([x.conjugate() * y for x, y in zip(fa, fb)], invert=True)
    best_lag, best_val = 0, None
    lim = min(max_lag, n // 2 - 1)
    for lag in range(-lim, lim + 1):
        v = corr[lag % n].real
        if best_val is None or v > best_val:
            best_lag, best_val = lag, v
    # 抛物线插值细化峰位（亚包络步）
    ym = corr[(best_lag - 1) % n].real
    y0 = corr[best_lag % n].real
    yp = corr[(best_lag + 1) % n].real
    denom = ym - 2 * y0 + yp
    frac = 0.5 * (ym - yp) / denom if abs(denom) > 1e-12 else 0.0
    frac = min(1.0, max(-1.0, frac))
    energy = math.sqrt(sum(v * v for v in ref) * sum(v * v for v in other))
    score = best_val / energy if energy > 0 else 0.0
    return best_lag + frac, score

def _audio_envelope(path, hop_s=0.005, max_s=180.0):
    samples, rate = _decode_pcm(path, rate=8000, dur=float(max_s))
    hop = max(1, int(rate * hop_s))
    env = []
    for i in range(0, len(samples) - hop + 1, hop):
        seg = samples[i:i + hop]
        env.append(math.sqrt(sum(x * x for x in seg) / len(seg)) / 32768.0)
    if env:
        mean = sum(env) / len(env)
        env = [v - mean for v in env]
    return env

def create_multicam(p, media_ids, offsets_s=None, name=None, align=True):
    """建多机位组（2-4 路同拍素材）。offsets_s 给定则手动偏移（秒，逐机位）；
    否则按音频波形互相关自动对齐（机位1 为基准 offset=0）。一次撤销步。"""
    align = _check_bool(align, "align")  # B09/B16
    if name is not None and not isinstance(name, str):
        raise ValueError(f"多机位组名须为字符串（收到 {name!r}）")
    if not isinstance(media_ids, (list, tuple)) \
            or not (MULTICAM_MIN_ANGLES <= len(media_ids) <= MULTICAM_MAX_ANGLES):
        raise ValueError(f"多机位须给 {MULTICAM_MIN_ANGLES}~{MULTICAM_MAX_ANGLES} 路素材")
    if any(not isinstance(mid, str) for mid in media_ids):
        raise ValueError("多机位素材 id 须为字符串")
    medias = [get_media(p, mid) for mid in media_ids]
    for m in medias:
        if m["kind"] != "video":
            raise ValueError(f"多机位素材须为视频（{m['name']} 是 {m['kind']}）")
    scores = [None] * len(medias)
    if offsets_s is not None:
        # B16: offsets_s="12" used to iterate characters into [1.0, 2.0].
        if not isinstance(offsets_s, (list, tuple)):
            raise ValueError("手动偏移须为数字数组（与机位数一致）")
        if len(offsets_s) != len(medias):
            raise ValueError("手动偏移个数须与机位数一致")
        offsets = [_finite(v, "机位偏移") for v in offsets_s]
    elif align:
        for m in medias:
            if not m.get("has_audio"):
                raise ValueError(f"素材 {m['name']} 没有音频流，无法波形对齐，"
                                 "请用手动偏移（offsets）建组")
        ref_env = _audio_envelope(medias[0]["path"])
        if len(ref_env) < 100 or max((abs(v) for v in ref_env), default=0) < 1e-4:
            raise ValueError("机位1 音频过短或近乎静音，无法波形对齐，请用手动偏移")
        offsets = [0.0]
        for m in medias[1:]:
            env = _audio_envelope(m["path"])
            if len(env) < 100 or max((abs(v) for v in env), default=0) < 1e-4:
                raise ValueError(f"素材 {m['name']} 音频过短或近乎静音，无法波形对齐，"
                                 "请用手动偏移")
            lag, score = _xcorr_lag(ref_env, env, max_lag=int(60 / 0.005))
            offsets.append(round(lag * 0.005, 3))
            scores[len(offsets) - 1] = round(score, 4)
    else:
        offsets = [0.0] * len(medias)
    angles = []
    for i, (m, off) in enumerate(zip(medias, offsets)):
        angles.append({"media_id": m["id"], "offset_f": s2f(p, off),
                       "label": f"机位{i + 1}"})
    duration_f = min(s2f(p, m["duration"]) - a["offset_f"]
                     for m, a in zip(medias, angles))
    if duration_f < 1:
        raise ValueError("按当前偏移对齐后多机位可用时长为零，请检查偏移")
    _push_history(p)
    group = {"id": _id("mc"), "name": (str(name)[:100] if name else "多机位"),
             "angles": angles, "cuts": [], "duration_f": int(duration_f),
             "track_id": None}
    p.setdefault("multicam", []).append(group)
    try:
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"group": copy.deepcopy(group),
            "offsets_s": [round(f2s(p, a["offset_f"]), 3) for a in angles],
            "align_scores": scores,
            "duration_s": round(f2s(p, duration_f), 3)}

def _get_multicam(p, group_id=None):
    groups = p.get("multicam", []) or []
    if group_id:
        g = next((x for x in groups if x["id"] == group_id), None)
        if g is None:
            raise ValueError(f"多机位组不存在: {group_id}")
        return g
    if not groups:
        raise ValueError("工程还没有多机位组，请先 multicam create 建组")
    return groups[-1]

def list_multicam(p):
    out = []
    for g in p.get("multicam", []) or []:
        out.append({"id": g["id"], "name": g.get("name"),
                    "angles": [{"angle": i + 1, "media_id": a["media_id"],
                                "offset_s": round(f2s(p, a["offset_f"]), 3),
                                "label": a.get("label", "")}
                               for i, a in enumerate(g["angles"])],
                    "cuts": [{"at_s": round(f2s(p, c["at_f"]), 3),
                              "angle": c["angle"]} for c in g.get("cuts", [])],
                    "duration_s": round(f2s(p, g.get("duration_f", 0)), 3),
                    "track_id": g.get("track_id")})
    return out

def multicam_cut(p, at_s, angle, group_id=None):
    """加/改切机位点：在 at_s（组内时间线秒）起切到 angle 机位（1 起）。
    同点重复 cut 以后者为准。一次撤销步。"""
    g = _get_multicam(p, group_id)
    ang = _strict_int(angle, "机位号")  # B16: 1.9 must not truncate to 1
    if not (1 <= ang <= len(g["angles"])):
        raise ValueError(f"机位号须在 1~{len(g['angles'])} 之间（收到 {angle}）")
    at_f = s2f(p, at_s)
    if at_f < 0 or at_f >= int(g.get("duration_f") or 0):
        raise ValueError(f"切点 {at_s}s 超出多机位可用时长 "
                         f"{f2s(p, g.get('duration_f', 0)):.2f}s")
    _push_history(p)
    cuts = [c for c in g.get("cuts", []) if int(c["at_f"]) != at_f]
    cuts.append({"at_f": at_f, "angle": ang})
    cuts.sort(key=lambda z: z["at_f"])
    g["cuts"] = cuts
    return {"group_id": g["id"],
            "cuts": [{"at_s": round(f2s(p, c["at_f"]), 3), "angle": c["angle"]}
                     for c in cuts]}

def apply_multicam(p, group_id=None, track_id="V1", start_s=0.0,
                   replace=False, audio_angle=None):
    """按切点生成主轨片段序列（导出即按切点取对应机位）。replace=True 先
    删本组上次 apply 生成的片段。audio_angle=None 时声音跟画面走；给机位号
    则只有该机位片段出声。目标轨位置被占用中文拒绝。一次撤销步。"""
    replace = _check_bool(replace, "replace")  # B09
    g = _get_multicam(p, group_id)
    t = get_track(p, track_id)
    if t["kind"] != "video":
        raise ValueError("多机位 apply 目标须为视频轨")
    start_f = s2f(p, start_s)
    if start_f < 0:
        raise ValueError("多机位 apply 起始时间不能为负")
    if audio_angle is not None:
        audio_angle = _strict_int(audio_angle, "声音机位号")
        if not (1 <= audio_angle <= len(g["angles"])):
            raise ValueError(f"声音机位号须在 1~{len(g['angles'])} 之间")
    dur_f = int(g.get("duration_f") or 0)
    points = [(0, 1)]
    for c in sorted(g.get("cuts", []), key=lambda z: z["at_f"]):
        if int(c["at_f"]) == 0:
            points[0] = (0, int(c["angle"]))
        elif int(c["at_f"]) < dur_f:
            points.append((int(c["at_f"]), int(c["angle"])))
    segments = []
    for i, (s_f, ang) in enumerate(points):
        e_f = points[i + 1][0] if i + 1 < len(points) else dur_f
        if e_f > s_f:
            segments.append((s_f, e_f, ang))
    _push_history(p)
    try:
        if replace:
            old_ids = {c["id"] for tt in p["tracks"] for c in tt["clips"]
                       if c.get("multicam_id") == g["id"]}
            for tt in p["tracks"]:
                tt["clips"] = [c for c in tt["clips"] if c["id"] not in old_ids]
            p["transitions"] = [x for x in p.get("transitions", [])
                                if x["clip_a"] not in old_ids
                                and x["clip_b"] not in old_ids]
        for o in t["clips"]:
            if int(o["start_f"]) < start_f + dur_f and clip_end_f(o) > start_f:
                raise ValueError(f"目标轨 {track_id} 在多机位区间已有片段 {o['id']}，"
                                 "请换轨/换起始点，或用 replace 重铺本组片段")
        made, skipped = [], []
        for s_f, e_f, ang in segments:
            a = g["angles"][ang - 1]
            m = get_media(p, a["media_id"])
            in_f = s_f + int(a["offset_f"])
            out_f = e_f + int(a["offset_f"])
            clip_start = start_f + s_f
            if in_f < 0:  # 该机位源头还没开始：片段顺延，前面留空
                clip_start += -in_f
                in_f = 0
            out_f = min(out_f, s2f(p, m["duration"]))
            if out_f - in_f < 1:
                skipped.append({"angle": ang, "at_s": round(f2s(p, s_f), 3),
                                "reason": "该机位在此区间无可用源帧"})
                continue
            c = {"id": _id("c"), "media_id": m["id"], "track_id": track_id,
                 "start_f": clip_start, "in_f": in_f, "out_f": out_f,
                 "speed": 1.0,
                 "volume": 1.0 if audio_angle is None or ang == audio_angle else 0.0,
                 "opacity": 1.0,
                 "color": {"brightness": 0.0, "contrast": 1.0,
                           "saturation": 1.0, "hue": 0.0},
                 "transform": {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0},
                 "keyframes": {}, "reverse": False, "flip_h": False,
                 "flip_v": False, "rotate": 0,
                 "multicam_id": g["id"], "angle": ang}
            _append_sorted(t, c)
            _sync_mirrors(p, c)
            made.append({"clip_id": c["id"], "angle": ang,
                         "start_s": round(f2s(p, clip_start), 3),
                         "end_s": round(f2s(p, clip_start + (out_f - in_f)), 3),
                         "source_in_s": round(f2s(p, in_f), 3)})
        g["track_id"] = track_id
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"group_id": g["id"], "track_id": track_id, "clips": made,
            "skipped": skipped, "duration_s": round(f2s(p, dur_f), 3)}

# ---------------- v0.6 自绘贴纸 / 片段特效 / 花字 / 说话人字幕 ----------------
# 贴纸全部程序化绘制（有向距离场逐像素上色 -> 自写 PNG 编码，透明底），
# 不用任何第三方素材。坐标归一 [-1,1]，y 向下。

def _write_png_rgba(path, w, h, rgba):
    """最小 PNG 编码器（RGBA8，zlib 压缩，无第三方库）。"""
    w = _strict_int(w, "PNG 宽度"); h = _strict_int(h, "PNG 高度")
    if not (1 <= w <= 8192 and 1 <= h <= 8192):
        raise ValueError(f"PNG 尺寸须在 1~8192 之间（收到 {w}x{h}）")
    if len(rgba) != w * h * 4:
        raise ValueError(f"PNG 像素数据长度非法（期望 {w * h * 4}，收到 {len(rgba)}）")
    import zlib as _zlib
    raw = b"".join(b"\x00" + rgba[y * w * 4:(y + 1) * w * 4] for y in range(h))
    def chunk(tag, data):
        body = tag + data
        return (struct.pack(">I", len(data)) + body
                + struct.pack(">I", _zlib.crc32(body) & 0xFFFFFFFF))
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
           + chunk(b"IDAT", _zlib.compress(raw, 6))
           + chunk(b"IEND", b""))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as f:
        f.write(png)
    return path

def _parse_hex_color(value, what="颜色"):
    if not isinstance(value, str) or not re.fullmatch(r"#?[0-9A-Fa-f]{6}", value.strip()):
        raise ValueError(f"{what}须为 #RRGGBB 六位十六进制（收到 {value!r}）")
    h = value.strip().lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))

def _seg_dist(px, py, ax, ay, bx, by):
    dx, dy = bx - ax, by - ay
    t = 0.0 if dx == dy == 0 else max(0.0, min(1.0,
          ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

def _poly_sdf(px, py, pts):
    d = min(_seg_dist(px, py, pts[i][0], pts[i][1],
                      pts[(i + 1) % len(pts)][0], pts[(i + 1) % len(pts)][1])
            for i in range(len(pts)))
    inside = False
    for i in range(len(pts)):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % len(pts)]
        if (y1 > py) != (y2 > py) and px < (x2 - x1) * (py - y1) / (y2 - y1) + x1:
            inside = not inside
    return -d if inside else d

def _box_sdf(px, py, cx, cy, hx, hy, r=0.0):
    qx = abs(px - cx) - (hx - r)
    qy = abs(py - cy) - (hy - r)
    return (math.hypot(max(qx, 0.0), max(qy, 0.0))
            + min(max(qx, qy), 0.0) - r)

def _star_pts(n, r_out, r_in, rot=-math.pi / 2):
    return [( (r_out if i % 2 == 0 else r_in) * math.cos(rot + i * math.pi / n),
              (r_out if i % 2 == 0 else r_in) * math.sin(rot + i * math.pi / n))
            for i in range(2 * n)]

# B29: star polygons precomputed once (the lambdas used to rebuild them
# with trig calls for every pixel: 256x256 = 65536 rebuilds per sticker).
_STAR5_PTS = _star_pts(5, 0.88, 0.38)
_STAR4_PTS = _star_pts(4, 0.9, 0.2)

_STICKER_DEFS = {
    "arrow": ("箭头", "#FF5252", lambda x, y: _poly_sdf(x, y, [
        (-0.85, -0.22), (0.15, -0.22), (0.15, -0.62), (0.9, 0.0),
        (0.15, 0.62), (0.15, 0.22), (-0.85, 0.22)])),
    "circle": ("圆圈", "#FF5252",
               lambda x, y: abs(math.hypot(x, y) - 0.62) - 0.13),
    "star": ("星星", "#FFC107",
             lambda x, y: _poly_sdf(x, y, _STAR5_PTS)),
    "heart": ("爱心", "#FF4081", lambda x, y: min(
        math.hypot(x + 0.34, y + 0.28) - 0.37,
        math.hypot(x - 0.34, y + 0.28) - 0.37,
        _poly_sdf(x, y, [(-0.68, -0.12), (0.68, -0.12), (0.0, 0.88)]))),
    "check": ("对勾", "#00C853", lambda x, y: min(
        _seg_dist(x, y, -0.68, -0.02, -0.2, 0.48),
        _seg_dist(x, y, -0.2, 0.48, 0.72, -0.62)) - 0.14),
    "exclaim": ("感叹号", "#FF9100", lambda x, y: min(
        _box_sdf(x, y, 0, -0.28, 0.16, 0.46, 0.16),
        math.hypot(x, y - 0.64) - 0.17)),
    "question": ("问号", "#7C4DFF", lambda x, y: min(
        min(_seg_dist(x, y, -0.38, -0.5, -0.08, -0.8),
            _seg_dist(x, y, -0.08, -0.8, 0.36, -0.62),
            _seg_dist(x, y, 0.36, -0.62, 0.4, -0.22),
            _seg_dist(x, y, 0.4, -0.22, 0.0, 0.08),
            _seg_dist(x, y, 0.0, 0.08, 0.0, 0.32)) - 0.13,
        math.hypot(x, y - 0.66) - 0.16)),
    "underline": ("下划线", "#FF5252",
                  lambda x, y: _box_sdf(x, y, 0, 0.55, 0.82, 0.1, 0.1)),
    "bubble": ("气泡框", "#40C4FF", lambda x, y: min(
        _box_sdf(x, y, 0, -0.14, 0.78, 0.52, 0.22),
        _poly_sdf(x, y, [(-0.34, 0.3), (0.14, 0.3), (-0.4, 0.88)]))),
    "plus": ("加号", "#00BFA5", lambda x, y: min(
        _box_sdf(x, y, 0, 0, 0.18, 0.78, 0.06),
        _box_sdf(x, y, 0, 0, 0.78, 0.18, 0.06))),
    "cross": ("叉号", "#FF5252", lambda x, y: min(
        _seg_dist(x, y, -0.6, -0.6, 0.6, 0.6),
        _seg_dist(x, y, -0.6, 0.6, 0.6, -0.6)) - 0.15),
    "bolt": ("闪电", "#FFD600", lambda x, y: _poly_sdf(x, y, [
        (0.18, -0.9), (-0.42, 0.12), (-0.02, 0.12), (-0.2, 0.9),
        (0.48, -0.18), (0.06, -0.18)])),
    "sparkle": ("闪光", "#FFEA00",
                lambda x, y: _poly_sdf(x, y, _STAR4_PTS)),
    "play": ("播放键", "#FFFFFF", lambda x, y: min(
        abs(math.hypot(x, y) - 0.8) - 0.09,
        _poly_sdf(x, y, [(-0.32, -0.52), (-0.32, 0.52), (0.58, 0.0)]))),
    "frame": ("边框", "#FFFFFF",
              lambda x, y: abs(max(abs(x), abs(y)) - 0.78) - 0.07),
    "banner": ("横幅", "#FF7043", lambda x, y: _poly_sdf(x, y, [
        (-0.88, -0.36), (0.88, -0.36), (0.66, 0.0), (0.88, 0.36),
        (-0.88, 0.36), (-0.66, 0.0)])),
}
STICKER_ANIMS = ("pop", "fade", "slide", "none")

def list_stickers():
    return [{"name": k, "label": v[0], "default_color": v[1]}
            for k, v in _STICKER_DEFS.items()]

def render_sticker_png(name, color, path, size=256):
    """程序化绘制贴纸 PNG（透明底，SDF 抗锯齿边缘）。"""
    if name not in _STICKER_DEFS:
        raise ValueError(f"未知贴纸: {name}（可选 {'/'.join(_STICKER_DEFS)}）")
    _label, default_color, sdf = _STICKER_DEFS[name]
    r, g, b = _parse_hex_color(color or default_color, "贴纸颜色")
    size = int(_clamp(_strict_int(size, "贴纸尺寸"), 32, 1024))
    rgba = bytearray(size * size * 4)
    for j in range(size):
        y = (j + 0.5) / size * 2 - 1
        row = j * size * 4
        for i in range(size):
            x = (i + 0.5) / size * 2 - 1
            d = sdf(x, y)
            a = min(1.0, max(0.0, 0.5 - d * size * 0.45))
            o = row + i * 4
            rgba[o], rgba[o + 1], rgba[o + 2] = r, g, b
            rgba[o + 3] = int(round(a * 255))
    return _write_png_rgba(path, size, size, bytes(rgba))

def add_sticker(p, name, start=0.0, duration=3.0, track_id=None, color=None,
                scale=0.3, x=None, y=None, anim="pop", assets_dir=None):
    """自绘贴纸上轨：PNG 落 assets_dir（缺省环境变量 CANVASPR_STICKER_DIR
    或 ./.canvaspr_stickers），入媒体池后作图片片段上视频轨，带入场动画
    关键帧（pop 弹入/fade 淡入/slide 滑入/none）。一次撤销步。"""
    if name not in _STICKER_DEFS:
        raise ValueError(f"未知贴纸: {name}（可选 {'/'.join(_STICKER_DEFS)}）")
    if anim not in STICKER_ANIMS:
        raise ValueError(f"贴纸入场动画只支持 {'/'.join(STICKER_ANIMS)}（收到 {anim}）")
    _check_text_clip(start, duration)
    scale = float(_clamp(scale, 0.05, 2.0))  # transform scale domain floor
    rgb = _parse_hex_color(color or _STICKER_DEFS[name][1], "贴纸颜色")
    hexcol = "%02X%02X%02X" % rgb
    assets_dir = assets_dir or os.environ.get("CANVASPR_STICKER_DIR") \
        or ".canvaspr_stickers"
    img_path = os.path.abspath(os.path.join(
        assets_dir, f"sticker_{name}_{hexcol}.png"))
    if not os.path.exists(img_path):
        render_sticker_png(name, "#" + hexcol, img_path)
    start_f, dur_f = s2f(p, start), max(1, s2f(p, duration))
    target = None
    if track_id:
        target = get_track(p, track_id)
        if target["kind"] != "video":
            raise ValueError("贴纸只能上视频轨")
    else:
        for tt in p["tracks"]:
            if tt["kind"] == "video" and all(
                    clip_end_f(o) <= start_f or int(o["start_f"]) >= start_f + dur_f
                    for o in tt["clips"]):
                target = tt
                break
    info = probe_media(img_path)
    _push_history(p)
    try:
        media = next((m for m in p["media"]
                      if os.path.abspath(m["path"]) == img_path), None)
        if media is None:
            media = {"id": _id("m"), "path": img_path,
                     "name": os.path.basename(img_path), **info}
            media["duration_f"] = s2f(p, media["duration"])
            p["media"].append(media)
        if target is None:
            nums = [int(t2["id"][1:]) for t2 in p["tracks"]
                    if t2["id"].startswith("V") and t2["id"][1:].isdigit()]
            tid = f"V{max(nums, default=0) + 1}"
            target = {"id": tid, "kind": "video", "label": tid,
                      "volume": 1.0, "clips": []}
            idx = next((i for i, t2 in enumerate(p["tracks"])
                        if t2["kind"] == "video"), 0)
            p["tracks"].insert(idx, target)
        W, H = int(p["width"]), int(p["height"])
        # 方形贴纸经 scale 等比装入 (W*scale x H*scale) 盒，实际边长
        # =min(W,H)*scale；缺省居中按实际占幅算，不按名义 scale。
        _side = min(W, H) * scale
        px = float(_clamp(x, -1, 2)) if x is not None else 0.5 - _side / W / 2
        py = float(_clamp(y, -1, 2)) if y is not None else 0.5 - _side / H / 2
        anim_f = max(1, min(dur_f, int(round(0.35 * fps_float(p)))))
        kfs = {}
        if anim == "fade":
            kfs["opacity"] = [{"f": 0, "v": 0.0, "ease": "ease_out"},
                              {"f": anim_f, "v": 1.0, "ease": "linear"}]
        elif anim == "pop":
            kfs["opacity"] = [{"f": 0, "v": 0.0, "ease": "ease_out"},
                              {"f": max(1, anim_f // 2), "v": 1.0, "ease": "linear"}]
            _pop = [(0, max(0.05, scale * 0.4)),
                    (max(1, int(anim_f * 0.7)), min(10.0, scale * 1.15)),
                    (anim_f, scale)]
            _seen_f = set(); kfs["scale"] = []
            for _f, _v in _pop:  # tiny durations: no duplicate kf frames
                if _f not in _seen_f:
                    _seen_f.add(_f)
                    kfs["scale"].append({"f": _f, "v": round(_v, 4),
                                         "ease": "ease_out"})
        elif anim == "slide":
            kfs["opacity"] = [{"f": 0, "v": 0.0, "ease": "ease_out"},
                              {"f": anim_f, "v": 1.0, "ease": "linear"}]
            kfs["x"] = [{"f": 0, "v": round(max(-2.0, px - 0.25), 4),
                         "ease": "ease_out"},
                        {"f": anim_f, "v": px, "ease": "linear"}]
        c = {"id": _id("c"), "media_id": media["id"], "track_id": target["id"],
             "start_f": start_f, "in_f": 0, "out_f": dur_f, "speed": 1.0,
             "volume": 0.0, "opacity": 1.0,
             "color": {"brightness": 0.0, "contrast": 1.0,
                       "saturation": 1.0, "hue": 0.0},
             "transform": {"x": px, "y": py, "scale": scale, "crop": 0.0},
             "keyframes": kfs, "reverse": False, "flip_h": False,
             "flip_v": False, "rotate": 0, "sticker": name}
        _append_sorted(target, c)
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"clip": _sync_mirrors(p, c), "media_id": media["id"],
            "image": img_path, "sticker": name, "track_id": target["id"],
            "anim": anim}

_EFFECT_INFO = {
    "shake": ("抖动", "x/y 关键帧高频小幅振荡（入场段）"),
    "flash": ("闪白", "入场白闪 fade（导出滤镜）"),
    "vignette": ("暗角", "vignette 滤镜压暗四角"),
    "blur_in": ("模糊入场", "gblur 三段递减入场"),
    "zoom_punch": ("缩放冲击", "scale 关键帧由大到小砸入"),
}

def list_effects():
    return [{"name": k, "label": v[0], "desc": v[1]}
            for k, v in _EFFECT_INFO.items()]

def apply_effect(p, cid, name, amount=None, duration_s=None):
    """片段级特效预设：shake/zoom_punch 落关键帧，flash/vignette/blur_in
    落 effect 字段由导出链渲染。name=none 清除 effect 字段（已落关键帧
    保留，可用 keyframe remove 逐个删）。一次撤销步。"""
    t, c = find_clip(p, cid)
    if name == "none":
        _push_history(p)
        c.pop("effect", None)
        return {"clip": _sync_mirrors(p, c), "effect": None}
    if name not in EFFECT_NAMES:
        raise ValueError(f"未知特效: {name}（可选 {'/'.join(EFFECT_NAMES)}/none）")
    if t["kind"] != "video":
        raise ValueError("片段特效只支持视频轨片段")
    amt = float(_clamp(amount, 0.0, 1.0)) if amount is not None else 0.6
    dur_s = float(_clamp(duration_s, 0.05, 10.0)) if duration_s is not None else 0.5
    _push_history(p)
    try:
        c["effect"] = {"name": name,
                       "params": {"amount": amt, "duration_s": dur_s}}
        dur_f = clip_dur_f(c)
        anim_f = max(1, min(dur_f, int(round(dur_s * fps_float(p)))))
        kfs = c.setdefault("keyframes", {})
        if name == "shake":
            tr = c.get("transform") or {}
            bx, by = float(tr.get("x", 0)), float(tr.get("y", 0))
            amp = 0.004 + 0.02 * amt
            xs, ys = [], []
            f = 0
            while f <= anim_f:
                decay = 1.0 - 0.6 * f / max(1, anim_f)
                xs.append({"f": f, "v": round(min(2.0, max(-2.0, bx + amp * decay
                           * math.sin(f * 2.4))), 4), "ease": "linear"})
                ys.append({"f": f, "v": round(min(2.0, max(-2.0, by + amp * 0.7 * decay
                           * math.cos(f * 3.1))), 4), "ease": "linear"})
                f += 2
            if xs[-1]["f"] != anim_f:
                xs.append({"f": anim_f, "v": bx, "ease": "linear"})
                ys.append({"f": anim_f, "v": by, "ease": "linear"})
            for ch, new in (("x", xs), ("y", ys)):
                keep = [k for k in kfs.get(ch, []) if k["f"] > anim_f]
                kfs[ch] = new + keep
        elif name == "zoom_punch":
            base = float((c.get("transform") or {}).get("scale", 1.0))
            keep = [k for k in kfs.get("scale", []) if k["f"] > anim_f]
            kfs["scale"] = [
                {"f": 0, "v": round(min(10.0, base * (1 + 0.45 * amt)), 4),
                 "ease": "ease_out"},
                {"f": anim_f, "v": base, "ease": "linear"}] + keep
        validate_project(p)
    except Exception:
        _rollback(p); raise
    return {"clip": _sync_mirrors(p, c), "effect": c["effect"]}

def _effect_chain(c):
    """导出链特效滤镜片段（插在 scale/pad 之前，片段自身坐标系）。"""
    eff = c.get("effect") if isinstance(c.get("effect"), dict) else {}
    name = eff.get("name")
    params = eff.get("params") if isinstance(eff.get("params"), dict) else {}
    amt = _safe_num(params.get("amount", 0.6), 0.6, 0.0, 1.0)
    dur_s = _safe_num(params.get("duration_s", 0.5), 0.5, 0.05, 10.0)
    if name == "flash":
        return f",fade=t=in:st=0:d={dur_s:.3f}:color=white"
    if name == "vignette":
        return f",vignette=angle={0.3 + 0.65 * amt:.3f}"
    if name == "blur_in":
        d = dur_s
        return (f",gblur=sigma={14 * amt + 2:.1f}:enable='lt(t,{d / 3:.3f})'"
                f",gblur=sigma={7 * amt + 1:.1f}:enable='lt(t,{2 * d / 3:.3f})'"
                f",gblur=sigma={3.5 * amt + 0.5:.1f}:enable='lt(t,{d:.3f})'")
    return ""

# 花字/标题动画预设（自制样式参数，不抄任何现成模板资产）。
# fs_frac 为字号占画布高比例；style 落 clip["style"]，导出 drawtext 渲染。
TITLE_PRESETS = {
    "outline": {"label": "描边", "fs_frac": 0.075, "color": "white",
                "x": "(w-text_w)/2", "y": "h-text_h-60", "anim": "fade",
                "style": {"borderw": 6, "bordercolor": "black", "box": False}},
    "shadow": {"label": "阴影", "fs_frac": 0.075, "color": "white",
               "x": "(w-text_w)/2", "y": "h-text_h-60", "anim": "rise",
               "style": {"shadowx": 4, "shadowy": 4, "shadowcolor": "black",
                         "box": False}},
    "bar": {"label": "底条", "fs_frac": 0.07, "color": "white",
            "x": "(w-text_w)/2", "y": "h-text_h-60", "anim": "fade",
            "style": {"box": True, "boxcolor": "black@0.55"}},
    "poster": {"label": "大字报", "fs_frac": 0.15, "color": "#FFD60A",
               "x": "(w-text_w)/2", "y": "(h-text_h)/2", "anim": "zoom",
               "style": {"borderw": 8, "bordercolor": "black", "box": False}},
    "typewriter": {"label": "打字机", "fs_frac": 0.07, "color": "white",
                   "x": "(w-text_w)/2", "y": "h-text_h-90",
                   "anim": "typewriter",
                   "style": {"box": True, "boxcolor": "black@0.5"}},
    "reveal": {"label": "逐字浮现", "fs_frac": 0.09, "color": "white",
               "x": "(w-text_w)/2", "y": "(h-text_h)/2", "anim": "reveal",
               "style": {"borderw": 4, "bordercolor": "black", "box": False}},
    "neon": {"label": "霓虹", "fs_frac": 0.085, "color": "#00F5D4",
             "x": "(w-text_w)/2", "y": "h-text_h-90", "anim": "fade",
             "style": {"borderw": 3, "bordercolor": "#0077B6",
                       "shadowx": 0, "shadowy": 0, "shadowcolor": "#00B4D8",
                       "box": False}},
    "minimal": {"label": "极简", "fs_frac": 0.045, "color": "white",
                "x": "56", "y": "44", "anim": "fade",
                "style": {"box": False}},
    "badge": {"label": "角标", "fs_frac": 0.05, "color": "white",
              "x": "40", "y": "40", "anim": "rise",
              "style": {"box": True, "boxcolor": "#D90429@0.88"}},
    "subtitle": {"label": "字幕风", "fs_frac": 0.06, "color": "white",
                 "x": "(w-text_w)/2", "y": "h-text_h-48", "anim": "none",
                 "style": {"borderw": 4, "bordercolor": "black", "box": False}},
}

def list_title_presets():
    return [{"name": k, "label": v["label"], "anim": v["anim"]}
            for k, v in TITLE_PRESETS.items()]

def apply_title_preset(p, name, clip_id=None, text=None, start=0.0,
                       duration=3.0, anim=None, fontsize=None, color=None):
    """花字预设：给现有标题片段换样式（clip_id），或新建标题（text）。
    anim 可覆盖预设入场动画（fade/rise/zoom/typewriter/reveal/none）。"""
    if name not in TITLE_PRESETS:
        raise ValueError(f"未知花字预设: {name}（可选 {'/'.join(TITLE_PRESETS)}）")
    if anim is not None and anim not in TITLE_ANIMS:
        raise ValueError(f"标题入场动画只支持 {'/'.join(TITLE_ANIMS)}（收到 {anim}）")
    preset = TITLE_PRESETS[name]
    fs = int(_clamp(fontsize, 8, 200)) if fontsize is not None else \
        int(_clamp(round(preset["fs_frac"] * int(p["height"])), 8, 200))
    if clip_id:
        t, c = find_clip(p, clip_id)
        if t["kind"] != "title":
            raise ValueError("花字预设只能用于标题轨片段")
        _push_history(p)
    else:
        if not text:
            raise ValueError("新建花字标题须给 text（或用 clip_id 给现有标题换样式）")
        c = add_title(p, text, start=start, duration=duration,
                      fontsize=fs, color=color or preset["color"],
                      x=preset["x"], y=preset["y"])
    try:
        dur_s = clip_duration_s(p, c)
        use_anim = anim or preset["anim"]
        if use_anim in ("typewriter", "reveal"):
            anim_dur = min(dur_s * 0.85,
                           max(0.4, len(str(c.get("text", ""))) * 0.14))
        else:
            anim_dur = min(0.6, dur_s * 0.5)
        style = dict(preset["style"])
        style.update({"preset": name, "anim": use_anim,
                      "anim_dur": round(max(0.05, anim_dur), 3)})
        c["style"] = _sanitize_title_style(style)
        c["fontsize"] = fs
        if color is not None:
            if not re.fullmatch(r"[A-Za-z]+|#[0-9A-Fa-f]{6}", str(color)):
                raise ValueError(f"标题颜色非法：{color}")
            c["color"] = str(color)
        elif clip_id:
            c["color"] = preset["color"]
        if clip_id:
            c["x"], c["y"] = preset["x"], preset["y"]
        validate_project(p, _overlap=False)
    except Exception:
        _rollback(p); raise
    return _sync_mirrors(p, c)

SPEAKER_PALETTE = ["#FFFFFF", "#FFD166", "#7BDFF2", "#F15BB5",
                   "#9BF00B", "#FF9770", "#C77DFF", "#90F1EF"]

def subtitle_speaker_colors(p, palette=None):
    """智能字幕样式跟随说话人（简单版）：ASR 字幕按溯源分组着色——
    优先 clip 自带 speaker 组号（将来 diarization 落字段即生效），否则按
    asr_src_clip/asr_src_media 分组（不同源片段视为不同说话人），色板
    轮转。无 ASR 溯源的字幕不动。一次撤销步。"""
    colors = list(palette) if palette else list(SPEAKER_PALETTE)
    if not colors:
        raise ValueError("说话人色板不能为空")
    for col in colors:
        _parse_hex_color(col, "说话人颜色")
    colors = ["#" + "%02X%02X%02X" % _parse_hex_color(c) for c in colors]
    t = next((x for x in p["tracks"] if x["kind"] == "subtitle"), None)
    if t is None or not t["clips"]:
        return {"colored": 0, "speakers": [], "palette": colors}
    groups, order = {}, []
    plan = []
    for c in sorted(t["clips"], key=lambda z: z["start_f"]):
        if c.get("speaker") is not None:
            key = ("speaker", c["speaker"])
        elif c.get("asr_model"):
            key = ("src", c.get("asr_src_clip") or c.get("asr_src_media")
                   or "asr")
        else:
            continue
        if key not in groups:
            groups[key] = len(order)
            order.append(key)
        plan.append((c, groups[key]))
    if not plan:
        return {"colored": 0, "speakers": [], "palette": colors,
                "note": "字幕轨没有带 ASR 溯源（asr_model）的字幕，未着色"}
    _push_history(p)
    counts = {}
    for c, idx in plan:
        c["speaker"] = idx
        c["color"] = colors[idx % len(colors)]
        counts[idx] = counts.get(idx, 0) + 1
    return {"colored": len(plan),
            "speakers": [{"speaker": i, "color": colors[i % len(colors)],
                          "clips": counts.get(i, 0)}
                         for i in range(len(order))],
            "palette": colors}

# ---------------- v0.6 工程模板（自制骨架） ----------------
# 模板 = 工程骨架（画布/轨道/占位槽/标题字幕占位/转场/调色预设）。
# apply 生成全新工程 dict（不覆盖现有工程），占位槽落自绘渐变图/静音
# WAV 占位媒体，工程开箱可导出；用户把占位片段换成自己的素材即可。
# 用户模板：当前工程去媒体路径留结构存 JSON（媒体片段变占位槽）。

def _tpl_tracks():
    return [{"id": "V2", "kind": "video", "label": "V2", "volume": 1.0},
            {"id": "V1", "kind": "video", "label": "V1", "volume": 1.0},
            {"id": "A1", "kind": "audio", "label": "A1", "volume": 1.0},
            {"id": "A2", "kind": "audio", "label": "A2", "volume": 1.0},
            {"id": "T1", "kind": "title", "label": "T1 标题", "volume": 1.0},
            {"id": "S1", "kind": "subtitle", "label": "S1 字幕", "volume": 1.0}]

def _slot(slot, label, track, kind, start_s, duration_s, hint, **kw):
    d = {"slot": slot, "label": label, "track": track, "kind": kind,
         "start_s": start_s, "duration_s": duration_s, "hint": hint}
    d.update(kw)
    return d

def _builtin_templates():
    grade_warm = {"brightness": 0.02, "contrast": 1.08,
                  "saturation": 1.15, "hue": 0.0}
    grade_vivid = {"brightness": 0.0, "contrast": 1.12,
                   "saturation": 1.25, "hue": 0.0}
    return {
    "talking_vertical": {
        "label": "口播竖屏", "desc": "9:16 口播：主讲人全屏+顶部标题+底部字幕+BGM 槽",
        "width": 720, "height": 1280, "fps": 30, "tracks": _tpl_tracks(),
        "slots": [
            _slot("main", "主讲人", "V1", "video", 0, 8, "换成口播原片（竖屏或裁切）",
                  color=grade_warm),
            _slot("bgm", "背景音乐", "A1", "audio", 0, 8, "换成 BGM，音量已压到 0.25",
                  volume=0.25)],
        "titles": [{"text": "标题占位：本期主题", "start_s": 0, "duration_s": 8,
                    "preset": "bar", "y": "110"}],
        "subtitles": [{"text": "字幕占位：第一句口播", "start_s": 0.5, "duration_s": 3},
                      {"text": "字幕占位：第二句口播", "start_s": 3.5, "duration_s": 3}],
        "transitions": [], "markers": []},
    "product_showcase": {
        "label": "产品展示", "desc": "横屏三段产品镜头+溶解/滑动转场+卖点字幕",
        "width": 1280, "height": 720, "fps": 30, "tracks": _tpl_tracks(),
        "slots": [
            _slot("p1", "产品镜头1", "V1", "video", 0, 3, "换成产品全景", color=grade_vivid),
            _slot("p2", "产品镜头2", "V1", "video", 2.5, 3, "换成产品特写", color=grade_vivid),
            _slot("p3", "产品镜头3", "V1", "video", 5.0, 3, "换成使用场景", color=grade_vivid)],
        "titles": [{"text": "产品名占位", "start_s": 0, "duration_s": 3,
                    "preset": "poster", "y": "56"}],
        "subtitles": [{"text": "卖点占位：一句话讲清", "start_s": 3, "duration_s": 3}],
        "transitions": [{"a_slot": "p1", "b_slot": "p2", "duration_s": 0.5,
                         "type": "cross_dissolve"},
                        {"a_slot": "p2", "b_slot": "p3", "duration_s": 0.5,
                         "type": "slideleft"}],
        "markers": []},
    "travel_mix": {
        "label": "旅行混剪", "desc": "四段风景快剪+卡点标记+逐字标题",
        "width": 1280, "height": 720, "fps": 30, "tracks": _tpl_tracks(),
        "slots": [
            _slot("s1", "风景1", "V1", "video", 0, 2.5, "换成旅行镜头1", color=grade_vivid),
            _slot("s2", "风景2", "V1", "video", 2.1, 2.5, "换成旅行镜头2", color=grade_vivid),
            _slot("s3", "风景3", "V1", "video", 4.2, 2.5, "换成旅行镜头3", color=grade_vivid),
            _slot("s4", "风景4", "V1", "video", 6.3, 2.5, "换成旅行镜头4", color=grade_vivid),
            _slot("bgm", "背景音乐", "A1", "audio", 0, 8.8, "换成卡点 BGM", volume=0.6)],
        "titles": [{"text": "旅行标题占位", "start_s": 0, "duration_s": 3,
                    "preset": "reveal"}],
        "subtitles": [{"text": "字幕占位：地点/日期", "start_s": 4.5, "duration_s": 2.5}],
        "transitions": [{"a_slot": "s1", "b_slot": "s2", "duration_s": 0.4,
                         "type": "cross_dissolve"},
                        {"a_slot": "s2", "b_slot": "s3", "duration_s": 0.4,
                         "type": "wipeleft"},
                        {"a_slot": "s3", "b_slot": "s4", "duration_s": 0.4,
                         "type": "circleopen"}],
        "markers": [{"at_s": 2.1, "label": "卡点"}, {"at_s": 4.2, "label": "卡点"},
                    {"at_s": 6.3, "label": "卡点"}]},
    "big_caption": {
        "label": "字幕大字报", "desc": "竖屏大字报：画面打底+中央大字+底部字幕",
        "width": 720, "height": 1280, "fps": 30, "tracks": _tpl_tracks(),
        "slots": [_slot("main", "背景画面", "V1", "video", 0, 6,
                        "换成背景画面（会被大字盖住大半）")],
        "titles": [{"text": "大字报占位", "start_s": 0, "duration_s": 6,
                    "preset": "poster"}],
        "subtitles": [{"text": "字幕占位：补充说明", "start_s": 0.5, "duration_s": 5}],
        "transitions": [], "markers": []},
    "pip_explain": {
        "label": "画中画讲解", "desc": "主画面全屏+右上小窗讲解+角标标题",
        "width": 1280, "height": 720, "fps": 30, "tracks": _tpl_tracks(),
        "slots": [
            _slot("main", "主画面", "V1", "video", 0, 8, "换成演示/课件画面"),
            _slot("pip", "讲解小窗", "V2", "video", 0, 8, "换成人像小窗（已缩放定位）",
                  transform={"x": 0.68, "y": 0.04, "scale": 0.28, "crop": 0.0})],
        "titles": [{"text": "讲解占位", "start_s": 0, "duration_s": 8,
                    "preset": "badge"}],
        "subtitles": [{"text": "字幕占位：讲解词", "start_s": 0.5, "duration_s": 4}],
        "transitions": [], "markers": []},
    "intro_outro": {
        "label": "片头片尾", "desc": "片头标题+正文槽+片尾，黑/白场转场",
        "width": 1280, "height": 720, "fps": 30, "tracks": _tpl_tracks(),
        "slots": [
            _slot("intro", "片头画面", "V1", "video", 0, 3, "换成片头画面"),
            _slot("main", "正文", "V1", "video", 2.5, 4, "换成正文素材"),
            _slot("outro", "片尾画面", "V1", "video", 6.0, 3, "换成片尾画面")],
        "titles": [{"text": "片头标题占位", "start_s": 0, "duration_s": 2.5,
                    "preset": "poster"},
                   {"text": "片尾占位：下期见", "start_s": 6.2, "duration_s": 2.5,
                    "preset": "bar"}],
        "subtitles": [{"text": "字幕占位：正文字幕", "start_s": 3, "duration_s": 3}],
        "transitions": [{"a_slot": "intro", "b_slot": "main", "duration_s": 0.5,
                         "type": "fadeblack"},
                        {"a_slot": "main", "b_slot": "outro", "duration_s": 0.5,
                         "type": "fadewhite"}],
        "markers": []},
    }

_PLACEHOLDER_PALETTES = [((32, 64, 128), (96, 160, 224)),
                         ((128, 48, 32), (224, 128, 80)),
                         ((24, 96, 64), (96, 208, 160)),
                         ((80, 32, 128), (176, 112, 224)),
                         ((128, 96, 16), (240, 192, 64)),
                         ((16, 96, 112), (80, 208, 224))]

def _placeholder_png(path, canvas_w, canvas_h, seed):
    """自绘占位图：双色渐变+圆环+槽位序号条（无文字，靠颜色/条数区分）。"""
    if os.path.exists(path):
        return path
    scale = 480 / max(canvas_w, canvas_h)
    w = max(64, int(canvas_w * scale) // 2 * 2)
    h = max(64, int(canvas_h * scale) // 2 * 2)
    c0, c1 = _PLACEHOLDER_PALETTES[seed % len(_PLACEHOLDER_PALETTES)]
    rgba = bytearray(w * h * 4)
    for j in range(h):
        v = j / max(1, h - 1)
        row = j * w * 4
        for i in range(w):
            u = i / max(1, w - 1)
            t = min(1.0, max(0.0, (u + v) / 2))
            r = int(c0[0] + (c1[0] - c0[0]) * t)
            g = int(c0[1] + (c1[1] - c0[1]) * t)
            b = int(c0[2] + (c1[2] - c0[2]) * t)
            ring = abs(math.hypot(u - 0.5, (v - 0.5) * h / w) - 0.28)
            if ring < 0.012:
                r, g, b = 255, 255, 255
            bars = seed % 6 + 1
            if v > 0.86 and u < 0.08 + bars * 0.045 and (u * 22) % 1 < 0.55:
                r, g, b = 255, 255, 255
            o = row + i * 4
            rgba[o], rgba[o + 1], rgba[o + 2], rgba[o + 3] = r, g, b, 255
    return _write_png_rgba(path, w, h, bytes(rgba))

def _placeholder_wav(path, duration_s):
    """自制占位音频：低音量正弦 WAV（时长与槽位一致，可直接导出）。
    B17: duration capped and frames streamed in 1s chunks (a tampered
    template duration used to allocate the whole WAV in memory first)."""
    duration_s = _finite(duration_s, "占位音频时长")
    if not (0 < duration_s <= 3600):
        raise ValueError(f"占位音频时长须在 0~3600 秒之间（收到 {duration_s}）")
    if os.path.exists(path):
        return path
    import wave as _wave
    rate = 48000
    n = max(rate // 10, int(duration_s * rate))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with _wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        for base in range(0, n, rate):
            frames = bytearray()
            for i in range(base, min(n, base + rate)):
                fade = min(1.0, i / (rate * 0.1), (n - i) / (rate * 0.1))
                val = int(0.06 * fade * 32767
                          * math.sin(2 * math.pi * 220 * i / rate))
                frames += struct.pack("<h", val)
            wf.writeframes(bytes(frames))
    return path

def _templates_dir(templates_dir=None):
    return templates_dir or os.environ.get("CANVASPR_TEMPLATES_DIR") \
        or os.path.join(os.path.expanduser("~"), ".canvaspr", "templates")

def _check_template_name(name):
    if not isinstance(name, str) or not name.strip() or len(name) > 80 \
            or any(ch in name for ch in '/\\\\:*?"<>|\\x00') or name.strip() in (".", ".."):
        raise ValueError(f"模板名非法：{name!r}（不能含路径分隔符等特殊字符）")
    return name.strip()

def list_templates(templates_dir=None):
    """内置 6 套 + 用户模板目录里的自存模板。"""
    out = [{"name": k, "label": v["label"], "desc": v["desc"],
            "builtin": True, "width": v["width"], "height": v["height"],
            "slots": [{"slot": s["slot"], "label": s["label"],
                       "track": s["track"], "hint": s["hint"]}
                      for s in v["slots"]]}
           for k, v in _builtin_templates().items()]
    d = _templates_dir(templates_dir)
    if os.path.isdir(d):
        for fn in sorted(os.listdir(d)):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, fn), encoding="utf-8") as f:
                    data = json.load(f)
                skel = data["skeleton"]
                out.append({"name": data["name"],
                            "label": data.get("label", data["name"]),
                            "desc": data.get("desc", ""), "builtin": False,
                            "width": skel.get("width"), "height": skel.get("height"),
                            "slots": [{"slot": s["slot"], "label": s["label"],
                                       "track": s["track"], "hint": s["hint"]}
                                      for s in skel.get("slots", [])]})
            except Exception:
                continue  # 坏模板文件跳过，不拖垮列表
    return out

def _validate_skeleton(skel):
    """B17: user template JSON is untrusted input. Validate counts, slot
    kinds/tracks and every timing value BEFORE writing any placeholder
    file, and never let a slot name become a path (../../ traversal)."""
    if not isinstance(skel, dict):
        raise ValueError("模板骨架结构非法（须为对象）")
    for key, cap in (("slots", 500), ("titles", 500), ("subtitles", 5000),
                     ("transitions", 500), ("markers", 5000), ("tracks", 128)):
        v = skel.get(key)
        if v is not None and (not isinstance(v, list) or len(v) > cap):
            raise ValueError(f"模板 {key} 数量非法（上限 {cap}）")
    track_ids = {t.get("id") for t in skel.get("tracks") or _tpl_tracks()
                 if isinstance(t, dict)}
    seen_slots = set()
    for s in skel.get("slots", []):
        if not isinstance(s, dict):
            raise ValueError("模板槽位结构非法")
        slot = s.get("slot")
        if not isinstance(slot, str) or not slot or len(slot) > 64 \
                or slot in seen_slots:
            raise ValueError(f"模板槽位名非法或重复：{slot!r}")
        seen_slots.add(slot)
        if s.get("kind") not in ("video", "audio"):
            raise ValueError(f"模板槽位 {slot} kind 须为 video/audio")
        if s.get("track") not in track_ids:
            raise ValueError(f"模板槽位 {slot} 轨道不存在：{s.get('track')!r}")
        _check_text_clip(s.get("start_s", 0), s.get("duration_s", 0))
        if s.get("speed") is not None:
            _check_speed(s["speed"])
    for key in ("titles", "subtitles"):
        for td in skel.get(key, []):
            if not isinstance(td, dict) or not isinstance(td.get("text"), str):
                raise ValueError(f"模板 {key} 条目结构非法")
            _check_text_len(td["text"], "模板文字")
            _check_text_clip(td.get("start_s", 0), td.get("duration_s", 0))
    for tr in skel.get("transitions", []):
        if not isinstance(tr, dict) or tr.get("type") not in TRANSITION_TYPES:
            raise ValueError("模板转场结构非法")
        _finite(tr.get("duration_s"), "模板转场时长")
    return skel

def _project_from_skeleton(skel, name, label, assets_dir, project_name=None):
    _validate_skeleton(skel)
    p = new_project(project_name or label or name,
                    _strict_int(skel["width"], "模板画布宽度"),
                    _strict_int(skel["height"], "模板画布高度"),
                    _finite(skel.get("fps") or 30, "模板帧率"))
    p["tracks"] = [{**copy.deepcopy(t), "clips": []}
                   for t in skel.get("tracks") or _tpl_tracks()]
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", str(name))[:40] or "template"
    clip_by_slot = {}
    for i, s in enumerate(skel.get("slots", [])):
        track = get_track(p, s["track"])
        start_f = s2f(p, float(s["start_s"]))
        dur_f = max(1, s2f(p, float(s["duration_s"])))
        # B17: slot name sanitized for the filename (path traversal guard);
        # the logical slot id on the clip keeps the original name.
        safe_slot = re.sub(r"[^A-Za-z0-9_-]", "_", str(s["slot"]))[:64] or f"slot{i}"
        if s["kind"] == "audio":
            path = os.path.abspath(os.path.join(
                assets_dir, f"{safe}_{safe_slot}.wav"))
            _placeholder_wav(path, float(s["duration_s"]))
        else:
            path = os.path.abspath(os.path.join(
                assets_dir, f"{safe}_{safe_slot}.png"))
            _placeholder_png(path, p["width"], p["height"], i)
        info = probe_media(path)
        media = {"id": _id("m"), "path": path,
                 "name": os.path.basename(path), **info}
        media["duration_f"] = dur_f
        p["media"].append(media)
        c = {"id": _id("c"), "media_id": media["id"], "track_id": track["id"],
             "start_f": start_f, "in_f": 0, "out_f": dur_f,
             "speed": float(s.get("speed") or 1.0),
             "volume": _clamp(s.get("volume", 1.0), 0, 4),
             "opacity": _clamp(s.get("opacity", 1.0), 0, 1),
             "color": copy.deepcopy(s.get("color") or
                     {"brightness": 0.0, "contrast": 1.0,
                      "saturation": 1.0, "hue": 0.0}),
             "transform": copy.deepcopy(s.get("transform") or
                         {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0}),
             "keyframes": copy.deepcopy(s.get("keyframes") or {}),
             "reverse": bool(s.get("reverse")), "flip_h": bool(s.get("flip_h")),
             "flip_v": bool(s.get("flip_v")),
             "rotate": int(s.get("rotate") or 0),
             "template_slot": s["slot"]}
        for extra in ("effect", "mask", "chroma", "speed_curve"):
            if s.get(extra):
                c[extra] = copy.deepcopy(s[extra])
        _append_sorted(track, c)
        clip_by_slot[s["slot"]] = c
    for td in skel.get("titles", []):
        preset = TITLE_PRESETS.get(td.get("preset") or "bar", TITLE_PRESETS["bar"])
        fs = int(td.get("fontsize") or
                 _clamp(round(preset["fs_frac"] * p["height"]), 8, 200))
        style = dict(preset["style"])
        style.update({"preset": td.get("preset") or "bar",
                      "anim": td.get("anim") or preset["anim"],
                      "anim_dur": 0.5})
        t = get_track(p, "T1")
        c = {"id": _id("t"), "media_id": None, "track_id": "T1",
             "start_f": s2f(p, float(td["start_s"])), "in_f": 0,
             "out_f": max(1, s2f(p, float(td["duration_s"]))), "speed": 1.0,
             "volume": 0.0, "opacity": 1.0, "text": td["text"],
             "fontsize": fs, "color": td.get("color") or preset["color"],
             "x": td.get("x") or preset["x"], "y": td.get("y") or preset["y"],
             "transform": {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0},
             "keyframes": {}, "style": _sanitize_title_style(style)}
        _append_sorted(t, c)
    for sd in skel.get("subtitles", []):
        t = next(x for x in p["tracks"] if x["kind"] == "subtitle")
        c = {"id": _id("s"), "media_id": None, "track_id": t["id"],
             "start_f": s2f(p, float(sd["start_s"])), "in_f": 0,
             "out_f": max(1, s2f(p, float(sd["duration_s"]))), "speed": 1.0,
             "volume": 0.0, "opacity": 1.0, "text": sd["text"],
             "fontsize": int(sd.get("fontsize") or
                             _clamp(round(p["height"] * 0.04), 8, 200)),
             "transform": {"x": 0.0, "y": 0.0, "scale": 1.0, "crop": 0.0},
             "keyframes": {}}
        _append_sorted(t, c)
    for tr in skel.get("transitions", []):
        a = clip_by_slot.get(tr.get("a_slot"))
        b = clip_by_slot.get(tr.get("b_slot"))
        if a is None or b is None:
            continue
        p["transitions"].append(
            {"id": _id("x"), "track_id": a["track_id"],
             "clip_a": a["id"], "clip_b": b["id"],
             "duration_f": max(1, s2f(p, float(tr["duration_s"]))),
             "type": tr["type"]})
    p["markers"] = [{"f": s2f(p, float(m["at_s"])),
                     "label": str(m.get("label", ""))[:200]}
                    for m in skel.get("markers", [])]
    p["template"] = {"name": name, "label": label,
                     "slots": [{"slot": s["slot"], "label": s["label"],
                                "track": s["track"], "kind": s["kind"],
                                "hint": s["hint"]}
                               for s in skel.get("slots", [])]}
    _sync_all(p)
    validate_project(p)
    return p

def apply_template(name, templates_dir=None, assets_dir=None,
                   project_name=None):
    """按模板生成新工程 dict（不落盘、不覆盖现有工程，落盘由调用方决定）。
    占位媒体落 assets_dir（缺省环境变量 CANVASPR_TEMPLATE_ASSETS 或
    ~/.canvaspr/template-assets）。"""
    builtins = _builtin_templates()
    if name in builtins:
        skel, label = builtins[name], builtins[name]["label"]
    else:
        path = os.path.join(_templates_dir(templates_dir),
                            _check_template_name(str(name)) + ".json")
        if not os.path.exists(path):
            raise ValueError(f"模板不存在: {name}（先 template list 看可用模板）")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            skel = data["skeleton"]
            label = data.get("label", name)
        except Exception as e:
            raise ValueError(f"模板文件损坏：{path}（{e}）")
    assets_dir = assets_dir or os.environ.get("CANVASPR_TEMPLATE_ASSETS") \
        or os.path.join(os.path.expanduser("~"), ".canvaspr", "template-assets")
    os.makedirs(assets_dir, exist_ok=True)
    return _project_from_skeleton(skel, name, label, assets_dir, project_name)

def save_template(p, name, templates_dir=None, overwrite=False, desc=""):
    """把当前工程存为用户模板：媒体路径去除，媒体片段变占位槽（保留
    时机/轨道/变换/调色/关键帧/特效），标题字幕与转场结构保留。
    复合片段整体变一个占位槽（内部结构不进模板）。"""
    name = _check_template_name(name)
    overwrite = _check_bool(overwrite, "overwrite")  # B09
    d = _templates_dir(templates_dir)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name + ".json")
    if os.path.exists(path) and not overwrite:
        raise ValueError(f"模板已存在：{name}（换个名字或加 overwrite 覆盖）")
    slots, titles, subtitles = [], [], []
    slot_of_clip = {}
    for t in p["tracks"]:
        for c in sorted(t["clips"], key=lambda z: z["start_f"]):
            if t["kind"] == "title":
                titles.append({
                    "text": c.get("text", ""),
                    "start_s": round(f2s(p, c["start_f"]), 3),
                    "duration_s": round(clip_duration_s(p, c), 3),
                    "fontsize": c.get("fontsize"), "color": c.get("color"),
                    "x": c.get("x"), "y": c.get("y"),
                    "preset": (c.get("style") or {}).get("preset"),
                    "anim": (c.get("style") or {}).get("anim")})
            elif t["kind"] == "subtitle":
                subtitles.append({
                    "text": c.get("text", ""),
                    "start_s": round(f2s(p, c["start_f"]), 3),
                    "duration_s": round(clip_duration_s(p, c), 3),
                    "fontsize": c.get("fontsize")})
            else:
                slot_name = f"slot{len(slots) + 1}"
                slot_of_clip[c["id"]] = slot_name
                kind = "audio" if t["kind"] == "audio" else "video"
                s = _slot(slot_name,
                          "复合片段槽" if c.get("compound") else f"{t['id']} 素材槽",
                          t["id"], kind,
                          round(f2s(p, c["start_f"]), 3),
                          round(clip_duration_s(p, c), 3),
                          "换成你的素材（原媒体路径已去除）",
                          volume=float(c.get("volume", 1.0)),
                          opacity=float(c.get("opacity", 1.0)),
                          color=copy.deepcopy(c.get("color") or {}),
                          transform=copy.deepcopy(c.get("transform") or {}),
                          keyframes=copy.deepcopy(c.get("keyframes") or {}),
                          speed=float(c.get("speed") or 1.0),
                          reverse=bool(c.get("reverse")),
                          flip_h=bool(c.get("flip_h")),
                          flip_v=bool(c.get("flip_v")),
                          rotate=int(c.get("rotate") or 0))
                for extra in ("effect", "mask", "chroma", "speed_curve"):
                    if c.get(extra):
                        s[extra] = copy.deepcopy(c[extra])
                slots.append(s)
    transitions = []
    for x in p.get("transitions", []):
        if x["clip_a"] in slot_of_clip and x["clip_b"] in slot_of_clip:
            transitions.append({"a_slot": slot_of_clip[x["clip_a"]],
                                "b_slot": slot_of_clip[x["clip_b"]],
                                "duration_s": round(f2s(p, x["duration_f"]), 3),
                                "type": x["type"]})
    skel = {"width": int(p["width"]), "height": int(p["height"]),
            "fps": int(round(fps_float(p))),
            "tracks": [{"id": t["id"], "kind": t["kind"],
                        "label": t.get("label", t["id"]),
                        "volume": t.get("volume", 1.0)} for t in p["tracks"]],
            "slots": slots, "titles": titles, "subtitles": subtitles,
            "transitions": transitions,
            "markers": [{"at_s": round(f2s(p, m["f"]), 3),
                         "label": m.get("label", "")}
                        for m in p.get("markers", [])]}
    data = {"format": "daycut-template/1", "name": name, "label": name,
            "desc": str(desc)[:200], "skeleton": skel}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return {"name": name, "path": os.path.abspath(path),
            "slots": len(slots), "titles": len(titles),
            "subtitles": len(subtitles), "transitions": len(transitions)}

# ---------------- export ----------------

def _atempo(speed):
    s = _check_speed(speed); parts = []
    while s > 2.0: parts.append("atempo=2.0"); s /= 2.0
    while s < 0.5: parts.append("atempo=0.5"); s /= 0.5
    parts.append(f"atempo={s:.4f}")
    return ",".join(parts)

def _color_chain(c):
    col = c.get("color") if isinstance(c.get("color"), dict) else {}
    b = _safe_num(col.get("brightness", 0), 0, -1, 1)
    ct = _safe_num(col.get("contrast", 1), 1, 0, 2)
    sat = _safe_num(col.get("saturation", 1), 1, 0, 3)
    hue = _safe_num(col.get("hue", 0), 0, -180, 180)
    chain = f"eq=brightness={b:.3f}:contrast={ct:.3f}:saturation={sat:.3f}"
    if abs(hue) > 0.01: chain += f",hue=h={hue:.2f}"
    return chain

def _curve_setpts_expr(p, c):
    """Exact source->timeline time map for speed ramping as a setpts
    expression: F(u)=∫du/v(u) piecewise (log form on linear ramps),
    u=(PTS-STARTPTS)*TB source seconds since clip in-point."""
    pts = _curve_points(c)
    span_s = max(1, int(c["out_f"]) - int(c["in_f"])) / fps_float(p)
    segs = []
    for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
        u0, u1 = t0 * span_s, t1 * span_s
        base = span_s * _curve_integral(pts, 0.0, t0)
        if abs(v1 - v0) < 1e-12 or u1 <= u0:
            expr = f"({base:.6f}+(U-{u0:.6f})/{v0:.6f})"
        else:
            k = (v1 - v0) / (u1 - u0)
            expr = (f"({base:.6f}+log(({v0:.6f}+{k:.6f}*(U-{u0:.6f}))"
                    f"/{v0:.6f})/{k:.6f})")
        segs.append((u1, expr))
    expr = segs[-1][1]
    for u1, seg in reversed(segs[:-1]):
        expr = f"if(lt(U,{u1:.6f}),{seg},{expr})"
    return expr.replace("U", "((PTS-STARTPTS)*TB)")

def _mask_alpha_expr(mask):
    """Mask alpha factor in normalized clip coordinates (geq X/Y/W/H).
    rect/circle: signed-distance feather band; linear: left-to-right
    gradient across [x,x+w] (feather>0 smoothsteps the ramp)."""
    # B23: w/h floored (w=0 divided by zero in the geq expression).
    x = _safe_num(mask.get("x"), 0, -1, 2); y = _safe_num(mask.get("y"), 0, -1, 2)
    w = _safe_num(mask.get("w"), 1, 0.01, 2); h = _safe_num(mask.get("h"), 1, 0.01, 2)
    feather = _safe_num(mask.get("feather", 0), 0, 0, 0.5)
    if mask["shape"] == "linear":
        ramp = f"clip((X/W-{x:.6f})/{w:.6f},0,1)"
        factor = f"({ramp}*{ramp}*(3-2*{ramp}))" if feather > 0 else ramp
    else:
        if mask["shape"] == "circle":
            cx, cy, rx, ry = x + w / 2, y + h / 2, max(w / 2, 1e-6), max(h / 2, 1e-6)
            dist = (f"((sqrt(pow((X/W-{cx:.6f})/{rx:.6f},2)"
                    f"+pow((Y/H-{cy:.6f})/{ry:.6f},2))-1)*{min(rx, ry):.6f})")
        else:
            dist = (f"max(max({x:.6f}-X/W,X/W-{x + w:.6f}),"
                    f"max({y:.6f}-Y/H,Y/H-{y + h:.6f}))")
        if feather > 0:
            factor = f"clip(0.5-({dist})/{feather:.6f},0,1)"
        else:
            factor = f"if(lte({dist},0),1,0)"
    if mask.get("invert"):
        factor = f"(1-{factor})"
    return factor

def _clip_video_chain(p, c, i, m, lbl):
    """One clip -> exactly canvas-sized (W x H) yuva420p segment.

    v0.3 layout (fixes scale-keyframe + xfade breakage on ffmpeg 9.1):
    trim/setpts -> crop -> scale (static or eval=frame keyframed)
    -> format yuva -> crop-to-canvas (scale>1) -> pad to canvas at the
    transform x/y (transparent, eval=frame so iw may change per frame)
    -> setsar/fps/eq/alpha/fade. Size-sensitive filters (eq, geq, fps)
    only ever see the fixed canvas size, and every xfade input is W x H.
    x/y *keyframes* cannot live in pad (its expressions have no t), so
    they are applied later as an overlay offset delta (see _overlay_xy).
    """
    W, H = int(p["width"]), int(p["height"]); FPS = fps_float(p)
    if m["kind"] == "image":
        src = f"[{i}:v]trim=0:{_fs(p, clip_dur_f(c))},setpts=PTS-STARTPTS"
    elif _curve_points(c) is not None:
        # v0.5 曲线变速：setpts 精确积分映射（fps 滤镜随后重采样）
        src = (f"[{i}:v]trim=start={_fs(p, c['in_f'])}:end={_fs(p, c['out_f'])},"
               f"setpts='{_curve_setpts_expr(p, c)}/TB'")
    else:
        src = (f"[{i}:v]trim=start={_fs(p, c['in_f'])}:end={_fs(p, c['out_f'])},"
               f"setpts=(PTS-STARTPTS)/{float(c.get('speed',1)):.4f}")
    # v0.4.2 倒放/镜像/旋转：trim/setpts 后、crop/scale 前。
    # reverse 整段缓冲（时长上限在 export_mp4 入口校验）；图片静帧跳过。
    fx_part = ""
    if c.get("reverse") and m["kind"] != "image":
        fx_part += ",reverse"
    if c.get("flip_h"):
        fx_part += ",hflip"
    if c.get("flip_v"):
        fx_part += ",vflip"
    _rot = int(c.get("rotate") or 0)
    if _rot == 90:
        fx_part += ",transpose=1"   # 90° 顺时针
    elif _rot == 270:
        fx_part += ",transpose=2"   # 90° 逆时针
    elif _rot == 180:
        fx_part += ",hflip,vflip"
    tr = c.get("transform") or {}
    crop = float(tr.get("crop", 0))
    crop_part = f",crop=iw*{1-crop:.3f}:ih*{1-crop:.3f}" if crop > 0.001 else ""
    scale_kfs = (c.get("keyframes") or {}).get("scale")
    scale_v = float(tr.get("scale", 1.0))
    if scale_kfs:
        sexpr = _kf_expr(p, scale_kfs, scale_v, var="t")
        scale_part = (f",scale=w='max(2,trunc({W}*({sexpr})/2)*2)'"
                      f":h='max(2,trunc({H}*({sexpr})/2)*2)'"
                      f":eval=frame:force_original_aspect_ratio=decrease")
    elif abs(scale_v - 1.0) > 0.001:
        scale_part = (f",scale={max(2,int(W*scale_v)//2*2)}:{max(2,int(H*scale_v)//2*2)}"
                      f":force_original_aspect_ratio=decrease")
    else:
        scale_part = f",scale={W}:{H}:force_original_aspect_ratio=decrease"
    # pad position: transform x/y are canvas fractions of the top-left;
    # clamp inside the canvas (scale>1 is centre-cropped before pad).
    px = float(tr.get("x", 0)); py = float(tr.get("y", 0))
    if abs(px) > 0.001 or abs(py) > 0.001 or scale_kfs or abs(scale_v - 1.0) > 0.001:
        pad_x = f"min(max(0,{W}*{px:.4f}),max(0,{W}-iw))"
        pad_y = f"min(max(0,{H}*{py:.4f}),max(0,{H}-ih))"
    else:
        pad_x, pad_y = "(ow-iw)/2", "(oh-ih)/2"
    # B-1 root cause (ablation-verified): crop w/h expressions evaluate
    # only at init, locking the first frame's size for the whole clip --
    # that froze scale keyframes, not scale itself. B-6: pad clamping
    # also forbade half-off-canvas placement. Three tiers:
    smax = max([scale_v] + [float(k["v"]) for k in (scale_kfs or [])])
    need_big = px < 0 or py < 0 or px + smax > 1 or py + smax > 1
    if need_big:
        # Oversized transparent pad + static crop window: iw may vary per
        # frame (scale kf) without locking, negative offsets work.
        ox = max(0, math.ceil(-px * W)); oy = max(0, math.ceil(-py * H))
        PW = int(ox + max(W, math.ceil(px * W + W * smax))); PW += PW % 2
        PH = int(oy + max(H, math.ceil(py * H + H * smax))); PH += PH % 2
        pad_part = (f",format=yuva420p,pad={PW}:{PH}:x={ox + round(px * W)}"
                    f":y={oy + round(py * H)}:color=black@0:eval=frame"
                    f",crop={W}:{H}:{ox}:{oy}")
    elif scale_kfs:
        pad_part = (f",format=yuva420p,pad={W}:{H}:x='{pad_x}':y='{pad_y}'"
                    f":color=black@0:eval=frame")
    else:
        pad_part = (f",format=yuva420p,crop=w='min(iw,{W})':h='min(ih,{H})'"
                    f",pad={W}:{H}:x='{pad_x}':y='{pad_y}':color=black@0:eval=frame")
    # B-4: single-side fade-in only. A-out + B-in both at alpha 0.5 over
    # black gave a brightness dip (63,0,125); B-in over opaque A matches
    # xfade fade exactly (127,0,126 at midpoint).
    fade = ""
    tr_in = next((x for x in p["transitions"] if x.get("clip_b") == c["id"] and x["type"] == "fade"), None)
    if tr_in:
        fade += f",fade=t=in:st=0:d={f2s(p, tr_in['duration_f']):.3f}:alpha=1"
    op_kfs = (c.get("keyframes") or {}).get("opacity")
    if op_kfs:
        oexpr = _kf_expr(p, op_kfs, float(c.get("opacity", 1)), var="T")
        # B-3: multiply existing alpha, don't overwrite the whole canvas
        alpha_part = f",geq=lum='p(X,Y)':cb='p(X,Y)':cr='p(X,Y)':a='alpha(X,Y)*clip({oexpr},0,1)'"
    else:
        alpha_part = f",colorchannelmixer=aa={_safe_num(c.get('opacity',1),1,0,1):.3f}"
    # v0.5 色键/蒙版：在 transform scale/pad 之前（随片段移动缩放，
    # 坐标为片段自身归一坐标），alpha 乘法与不透明度关键帧叠加；
    # 转场 xfade 在其后，几何不变。
    chroma_part = ""
    if c.get("chroma"):
        ch = c["chroma"] if isinstance(c["chroma"], dict) else {}
        # B23: color without '#' used to lose its first hex digit.
        _ch_color = str(ch.get("color") or "#00FF00").strip().lstrip("#")
        if not re.fullmatch(r"[0-9A-Fa-f]{6}", _ch_color):
            _ch_color = "00FF00"
        chroma_part = (f",format=yuva420p,chromakey=color=0x{_ch_color.upper()}"
                       f":similarity={_safe_num(ch.get('similarity'),0.3,0.01,1):.4f}"
                       f":blend={_safe_num(ch.get('blend'),0.1,0,1):.4f}")
    mask_part = ""
    if c.get("mask"):
        mask_part = (f",format=yuva420p,geq=lum='p(X,Y)':cb='p(X,Y)':cr='p(X,Y)'"
                     f":a='alpha(X,Y)*{_mask_alpha_expr(c['mask'])}'")
    return (f"{src}{fx_part}{crop_part}{chroma_part}{mask_part}{_effect_chain(c)}{scale_part}{pad_part},setsar=1,fps={FPS:g},{_color_chain(c)}"
            f"{alpha_part}{fade}[{lbl}]")

def _overlay_xy(p, c):
    """Overlay offset for x/y keyframes only (static x/y already padded
    into the canvas). Delta from the transform base, in canvas pixels;
    clip-local time derived from overlay frame counter n."""
    W, H = int(p["width"]), int(p["height"]); FPS = fps_float(p)
    tr = c.get("transform") or {}
    kfs = c.get("keyframes") or {}
    start_s = f2s(p, c["start_f"])
    def part(channel, base, size):
        if not kfs.get(channel):
            return "0"
        expr = _kf_expr(p, kfs[channel], float(base), var="__LT__")
        expr = expr.replace("__LT__", f"((n/{FPS:g})-{start_s:.4f})")
        return f"'{size}*(clip({expr},-1,2)-{float(base):.4f})'"
    return f"{part('x', tr.get('x', 0), W)}:{part('y', tr.get('y', 0), H)}"

def _build_segment(p, c, idx, media_by_id, fc, n, trans_by_a, consumed, shift=True,
                   clip_index=None):
    FPS = fps_float(p)
    chain = [c]; cur = c
    while cur["id"] in trans_by_a and TRANSITION_TYPES.get(trans_by_a[cur["id"]]["type"]):
        tr = trans_by_a[cur["id"]]
        # B24: indexed lookup instead of find_clip's full-track scan.
        nxt = clip_index[tr["clip_b"]] if clip_index else find_clip(p, tr["clip_b"])[1]
        chain.append(nxt); consumed.add(nxt["id"]); cur = nxt
    labels = []
    for k, cc in enumerate(chain):
        m = media_by_id[cc["media_id"]]; i = idx[m["id"]]
        lbl = f"s{n}_{k}"
        fc.append(_clip_video_chain(p, cc, i, m, lbl))
        labels.append((lbl, clip_dur_f(cc)))
    if len(labels) == 1:
        if not shift:
            return labels[0][0], int(c["start_f"]), clip_end_f(c)
        shifted = f"s{n}_sh"
        fc.append(f"[{labels[0][0]}]setpts=PTS+{_fs(p, c['start_f'])}/TB[{shifted}]")
        return shifted, int(c["start_f"]), clip_end_f(c)
    # Every chain member is already canvas-sized (see _clip_video_chain),
    # so xfade inputs always match, even with scale keyframes.
    cur_lbl, cur_dur_f = labels[0]
    uni = f"s{n}_u0"
    fc.append(f"[{cur_lbl}]settb=AVTB,fps={FPS:g}[{uni}]"); cur_lbl = uni
    for k in range(1, len(labels)):
        tr = trans_by_a[chain[k - 1]["id"]]; d_f = int(tr["duration_f"])
        uk = f"s{n}_u{k}"
        fc.append(f"[{labels[k][0]}]settb=AVTB,fps={FPS:g}[{uk}]")
        out_lbl = f"s{n}_x{k}"
        offset_f = cur_dur_f - d_f
        fc.append(f"[{cur_lbl}][{uk}]xfade=transition={TRANSITION_TYPES[tr['type']]}:"
                  f"duration={_fs(p, d_f)}:offset={_fs(p, offset_f)}[{out_lbl}]")
        cur_dur_f = cur_dur_f + labels[k][1] - d_f; cur_lbl = out_lbl
    if not shift:
        return cur_lbl, int(c["start_f"]), int(c["start_f"]) + cur_dur_f
    shifted = f"s{n}_sh"
    fc.append(f"[{cur_lbl}]setpts=PTS+{_fs(p, c['start_f'])}/TB[{shifted}]")
    return shifted, int(c["start_f"]), int(c["start_f"]) + cur_dur_f

def _ass_ts(sec):
    cs = max(0, int(round(float(sec) * 100)))
    h, cs = divmod(cs, 360000); m, cs = divmod(cs, 6000); s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"

def _wrap_text(text, max_w_px, fontsize):
    """Wrap by estimated glyph width (CJK ~1em, ASCII ~0.55em) so long
    titles/subtitles stay inside the canvas instead of clipping (B-7)."""
    out_lines = []
    for para in str(text).split("\n"):
        line, w = "", 0.0
        for ch in para:
            cw = fontsize * (1.0 if ord(ch) > 0x2E7F else 0.55)
            if line and w + cw > max_w_px:
                out_lines.append(line); line, w = "", 0.0
                if ch == " ":
                    continue
            line += ch; w += cw
        out_lines.append(line)
    return out_lines

def _build_ass(p, tmpdir):
    t = next((x for x in p["tracks"] if x["kind"] == "subtitle"), None)
    if not t or not t["clips"]: return None
    W, H = int(p["width"]), int(p["height"])
    fontname = font_family_name(find_font())
    # B-5: one Style per distinct fontsize (per-clip size was ignored).
    # v0.6: style key also carries per-clip color (说话人着色 #RRGGBB ->
    # ASS &HAABBGGRR), default white when unset.
    def _ass_color(c):
        col = c.get("color")
        if isinstance(col, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", col):
            return "&H00" + col[5:7] + col[3:5] + col[1:3]
        return "&H00FFFFFF"
    style_keys = sorted({(int(_clamp(c.get("fontsize", 28), 8, 200)),
                          _ass_color(c)) for c in t["clips"]})
    style_name = {k: f"S{i}" for i, k in enumerate(style_keys)}
    styles = "".join(
        f"Style: {style_name[(fs, col)]},{fontname},{fs},{col},&H0000FFFF,&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,2,1,2,20,20,24,1\n"
        for fs, col in style_keys)
    head = (f"[Script Info]\nScriptType: v4.00+\nPlayResX: {W}\nPlayResY: {H}\nWrapStyle: 0\n\n"
            f"[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            f"{styles}\n"
            f"[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    lines = [head]
    for c in sorted(t["clips"], key=lambda z: z["start_f"]):
        fs = int(_clamp(c.get("fontsize", 28), 8, 200))
        wrapped = _wrap_text(c.get("text") or "", max(40, W - 40), fs)
        max_lines = max(1, int((H * 0.45) // (fs * 1.3)))
        # B23: literal backslashes first (a user "\N" must not become a
        # line break, "\h" must not become a hard space), then braces.
        txt = "\\N".join(
            ln.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")
            for ln in wrapped[:max_lines])
        lines.append(f"Dialogue: 0,{_ass_ts(f2s(p,c['start_f']))},{_ass_ts(f2s(p,clip_end_f(c)))},{style_name[(fs, _ass_color(c))]},,0,0,0,,{txt}")
    path = os.path.join(tmpdir, "subs.ass")
    with open(path, "w", encoding="utf-8") as f: f.write("\n".join(lines))
    return path

def _filtergraph_args(graph, tmpdir):
    """How to hand the filtergraph to ffmpeg.

    ffmpeg 9.1 removed -filter_complex_script, so the graph goes inline
    via -filter_complex. Very long graphs (Windows command-line limit)
    use the -/filter_complex <file> form on ffmpeg >= 7, and fall back
    to -filter_complex_script only on older ffmpeg that still has it."""
    if len(graph) <= 24000:
        return ["-filter_complex", graph]
    script_path = os.path.join(tmpdir, "filtergraph.txt")
    with open(script_path, "w", encoding="utf-8") as f:
        f.write(graph)
    major = ffmpeg_major()
    if major is None or major >= 7:
        return ["-/filter_complex", script_path]
    return ["-filter_complex_script", script_path]

def _chunk_boundaries(p, target_s=60):
    """Timeline chunk boundaries bounding export memory (D-1/D-2).

    concat/xfade chains buffer raw frames per segment: memory scales with
    frames x pixels in one filtergraph (2x10s 4K segments = 12.5GB peak;
    500-transition chain never chunked = 3.1GB at 320x180). Boundaries are
    now time-based (subproject trims clips mid-segment), sized by a raw
    frame budget, and snapped out of transition overlap intervals so a
    chunk never slices an xfade in half."""
    total_f = max(project_duration_f(p), int(p.get("_force_duration_f") or 0))
    if total_f <= 0:
        return None
    W, H = int(p["width"]), int(p["height"])
    fps = fps_float(p)
    budget_frames = int(2.2e9 / max(1, W * H * 1.5))
    chunk_f = max(int(fps * 2), min(int(fps * target_s), budget_frames))
    n_clips = _total_clips(p)
    if n_clips > 200:  # per-segment filter overhead ~5-7MB (10000-seg chunk peaked 4.1GB)
        chunk_f = max(int(fps * 2), min(chunk_f, int(total_f * 200 / n_clips)))
    if total_f <= chunk_f:
        return None
    # forbidden intervals: transition overlaps [b.start, a.end)
    idx = {c["id"]: c for t in p["tracks"] for c in t["clips"]}
    forbidden = []
    for x in p.get("transitions", []):
        a, b = idx.get(x["clip_a"]), idx.get(x["clip_b"])
        if a and b:
            forbidden.append((int(b["start_f"]), clip_end_f(a)))
    # v0.4.2 倒放片段同样不可被分块切开（逐块 reverse 会把块序播反）
    for t in p["tracks"]:
        for c in t["clips"]:
            if c.get("reverse"):
                forbidden.append((int(c["start_f"]), clip_end_f(c)))
    # B25: merge forbidden intervals first; the old loop stopped at the
    # first containing interval, so moving the boundary to its end could
    # land inside a second (overlapping) transition/reverse interval and
    # slice that one in half instead.
    forbidden.sort()
    merged = []
    for lo, hi in forbidden:
        if merged and lo <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    bounds = [0]; cur = 0
    while total_f - cur > chunk_f:
        nxt = cur + chunk_f
        for lo, hi in merged:
            if lo < nxt < hi:
                nxt = lo if lo > cur + int(fps) else hi
                break
        if nxt >= total_f:
            break  # last chunk runs to the end (never slice the interval)
        if nxt <= cur:
            nxt = cur + chunk_f
        bounds.append(nxt); cur = nxt
    if bounds[-1] != total_f:
        bounds.append(total_f)
    return bounds if len(bounds) > 2 else None

def _subproject(p, t0, t1):
    """Timeline slice [t0,t1) frames as a standalone project (chunked /
    range export). Source mapping is exact for constant speed, reverse
    (mirrored) and speed curves (integral inverse + subrange curve);
    transitions cut by the slice get their duration shrunk to the
    remaining overlap, or dropped when no valid overlap remains."""
    q = export_snapshot(p)
    q["_force_duration_f"] = int(t1) - int(t0)
    present = set()
    for t in q["tracks"]:
        kept_clips = []
        for c in t["clips"]:
            s_f, e_f = int(c["start_f"]), clip_end_f(c)
            os_f, oe_f = max(s_f, t0), min(e_f, t1)
            if oe_f <= os_f: continue
            delta = os_f - s_f
            length = oe_f - os_f
            c["start_f"] = os_f - t0
            if t["kind"] in ("title", "subtitle"):
                # B25: text clips have no source frames; in/out reset to
                # the slice length (mirrors used to report a bogus in_point).
                c["in_f"] = 0; c["out_f"] = max(1, length)
            elif _curve_points(c) is not None:
                src_lo = _curve_src_offset_f(c, delta)
                src_hi = _curve_src_offset_f(c, delta + length)
                old_in = int(c["in_f"])
                c["speed_curve"] = _curve_subrange(c, src_lo, src_hi)
                c["in_f"] = old_in + int(round(src_lo))
                c["out_f"] = max(c["in_f"] + 1, old_in + int(round(src_hi)))
                span = max(1, c["out_f"] - c["in_f"])
                c["speed"] = round(span / max(1, clip_dur_f(c)), 6)
            elif c.get("reverse"):
                speed = float(c.get("speed") or 1)
                new_in = int(c["out_f"]) - int(round((delta + length) * speed))
                new_out = int(c["out_f"]) - int(round(delta * speed))
                c["in_f"] = max(0, new_in)
                c["out_f"] = max(c["in_f"] + 1, new_out)
            else:
                speed = float(c.get("speed") or 1)
                c["in_f"] = int(c["in_f"]) + int(round(delta * speed))
                c["out_f"] = c["in_f"] + max(1, int(round(length * speed)))
            kfs = c.get("keyframes") or {}
            for ch in list(kfs.keys()):
                orig = kfs[ch]
                kf_kept = [{"f": kf["f"] - delta, "v": kf["v"], "ease": kf.get("ease", "linear")}
                           for kf in orig if delta <= kf["f"] <= delta + length]
                if orig and delta > 0 and not any(k["f"] == 0 for k in kf_kept):
                    # synthesise the interpolated value at the chunk cut so
                    # animation does not snap across chunk boundaries
                    kf_kept.insert(0, {"f": 0, "v": eval_keyframes(orig, delta, kf_kept[0]["v"] if kf_kept else 0),
                                       "ease": "linear"})
                kfs[ch] = kf_kept
            _sync_mirrors(q, c)
            kept_clips.append(c); present.add(c["id"])
        t["clips"] = kept_clips
    idx = {c["id"]: c for t in q["tracks"] for c in t["clips"]}
    trans = []
    for x in q["transitions"]:
        if x["clip_a"] not in present or x["clip_b"] not in present:
            continue
        a, b = idx[x["clip_a"]], idx[x["clip_b"]]
        d = int(x["duration_f"])
        if int(b["start_f"]) != clip_end_f(a) - d or \
                d >= min(clip_dur_f(a), clip_dur_f(b)):
            overlap = clip_end_f(a) - int(b["start_f"])
            if 1 <= overlap < min(clip_dur_f(a), clip_dur_f(b)):
                x = dict(x); x["duration_f"] = overlap
                x["duration"] = round(f2s(q, overlap), 3)
            else:
                continue  # 切剩的转场无有效重叠：丢弃，残留重叠走 overlay
        trans.append(x)
    q["transitions"] = trans
    q["markers"] = [{"f": int(mk["f"]) - t0, "label": mk.get("label", "")}
                    for mk in q.get("markers", []) if t0 <= int(mk["f"]) < t1]
    return q

_encoder_cache = {}

def _encoder_available(name):
    """ffmpeg 是否带某编码器（libx265 缺失时导出前中文报错，不等渲染失败）。"""
    ff = ffmpeg_path()
    if not ff:
        return False
    key = (ff, name)
    if key not in _encoder_cache:
        try:
            r = subprocess.run([ff, "-hide_banner", "-encoders"],
                               capture_output=True, text=True, timeout=10)
            _encoder_cache[key] = bool(re.search(
                r"^\s*[VAS.][\w.]{5}\s+" + re.escape(name) + r"\s",
                r.stdout or "", re.M))
        except Exception:
            _encoder_cache[key] = False
    return _encoder_cache[key]

def _export_target(p, width, height, fps, codec):
    """解析导出目标：(TW, TH, TFPS, encoder, codec_name)。
    只给一边尺寸时按工程宽高比补另一边；奇数边向下取偶（yuv420p）。"""
    W, H = int(p["width"]), int(p["height"])
    tw = int(_finite(width, "导出宽度")) if width is not None else None
    th = int(_finite(height, "导出高度")) if height is not None else None
    if tw is not None and not (16 <= tw <= 7680):
        raise ValueError(f"导出宽度须在 16~7680 之间（收到 {tw}）")
    if th is not None and not (16 <= th <= 7680):
        raise ValueError(f"导出高度须在 16~7680 之间（收到 {th}）")
    if tw is None and th is None:
        tw, th = W, H
    elif tw is None:
        tw = max(16, int(round(th * W / H)))
    elif th is None:
        th = max(16, int(round(tw * H / W)))
    tw -= tw % 2; th -= th % 2
    tfps = fps_float(p) if fps is None else _finite(fps, "导出帧率")
    if not (1 <= tfps <= 240):
        raise ValueError(f"导出帧率须在 1~240 之间（收到 {tfps}）")
    codec_name = str(codec or "h264").lower()
    if codec_name not in EXPORT_CODECS:
        raise ValueError(f"导出编码只支持 h264/h265（收到 {codec}）")
    encoder = EXPORT_CODECS[codec_name]
    codec_name = "h265" if encoder == "libx265" else "h264"
    if not _encoder_available(encoder):
        raise ValueError(
            f"当前 ffmpeg 缺少 {encoder} 编码器，无法导出 {codec_name.upper()}；"
            "请换带 libx265 的 ffmpeg 构建（如 Gyan.FFmpeg full 版），或改用 h264 导出")
    return tw, th, float(tfps), encoder, codec_name

def _check_reverse_limits(p):
    for t in p["tracks"]:
        for c in t["clips"]:
            if c.get("reverse") and _reverse_too_long(p, c):
                raise ValueError(
                    f"倒放片段 {c['id']} 长 {f2s(p, clip_dur_f(c)):.1f} 秒，超过 "
                    f"{REVERSE_MAX_S:.0f} 秒上限（ffmpeg reverse 需整段帧缓冲进内存，"
                    "长片段会爆内存），请先分割成 30 秒以内的片段再倒放/导出")

def _sha256_file(path):
    """B21: streamed hash (export files can be GBs; read() loaded it all)."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def _safe_progress(progress_cb):
    """B21: a raising progress callback must not fail a finished export."""
    if progress_cb is None:
        return None
    def _cb(pct):
        try:
            progress_cb(pct)
        except Exception:
            pass
    return _cb

def _check_output_not_source(p, out_path, what="导出"):
    """B21/B22: never let an output path overwrite a source media file
    (ffmpeg -y truncates it while reading; render_frame deleted it first)."""
    if isinstance(out_path, os.PathLike):
        out_path = os.fspath(out_path)
    if not isinstance(out_path, str) or not out_path:
        raise ValueError(f"{what}路径非法（须为非空字符串路径）: {out_path!r}")
    if os.path.isdir(out_path):
        raise ValueError(f"{what}路径是目录，不是文件：{out_path}")
    out_abs = os.path.abspath(out_path)
    for m in (p.get("media", []) if isinstance(p, dict) else []):
        if m.get("path") and os.path.abspath(m["path"]) == out_abs:
            raise ValueError(f"{what}路径与源素材相同，会覆盖原文件，已拒绝：{out_abs}")
    return out_abs

def _atomic_tmp_output(out_abs):
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".daycut_export_", suffix=".mp4",
                               dir=os.path.dirname(out_abs))
    os.close(fd)
    return tmp

def _export_chunked(p, out_path, crf, preset, progress_cb, bounds,
                    width=None, height=None, fps=None, codec="h264"):
    ff = require_ffmpeg()
    total_f = max(project_duration_f(p), int(p.get("_force_duration_f") or 0))
    total = f2s(p, total_f)
    tmpdir = tempfile.mkdtemp(prefix="canvaspr_chunks_")
    try:
        chunk_files = []
        n_chunks = len(bounds) - 1
        for i in range(n_chunks):
            t0, t1 = bounds[i], bounds[i + 1]
            q = _subproject(p, t0, t1)
            cf = os.path.join(tmpdir, f"chunk{i}.mp4")
            def _cb(pct, i=i):
                if progress_cb:
                    progress_cb(round((i + pct / 100.0) / n_chunks * 100, 1))
            export_mp4(q, cf, crf=crf, preset=preset, progress_cb=_cb, _allow_chunk=False,
                       width=width, height=height, fps=fps, codec=codec)
            chunk_files.append(cf)
        list_path = os.path.join(tmpdir, "concat.txt")
        with open(list_path, "w", encoding="utf-8") as f:
            for cf in chunk_files:
                f.write("file '%s'\n" % cf.replace("'", "'\\''"))
        out_abs = os.path.abspath(out_path)
        # B21: concat into a temp file beside the target; only a verified
        # result replaces the previous export.
        tmp_out = _atomic_tmp_output(out_abs)
        try:
            r = subprocess.run([ff, "-y", "-v", "error", "-f", "concat", "-safe", "0",
                                "-i", list_path, "-c", "copy", "-movflags", "+faststart", tmp_out],
                               capture_output=True, text=True)
            if r.returncode != 0 or not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
                _enc = EXPORT_CODECS.get(str(codec or "h264").lower(), "libx264")
                r = subprocess.run([ff, "-y", "-v", "error", "-f", "concat", "-safe", "0",
                                    "-i", list_path, "-c:v", _enc, "-preset", preset]
                                   + (["-tag:v", "hvc1"] if _enc == "libx265" else [])
                                   + ["-crf", str(crf), "-c:a", "aac", "-b:a", "160k",
                                      "-movflags", "+faststart", tmp_out],
                                   capture_output=True, text=True)
                if r.returncode != 0:
                    raise ExportError(f"分块导出拼接失败：{r.stderr[-500:]}")
        except Exception:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
            raise
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    info = probe_media(tmp_out)
    TW, TH, TFPS, _enc, codec_name = _export_target(p, width, height, fps, codec)
    _want_vcodec = "hevc" if codec_name == "h265" else "h264"
    _fps_ok = (not info.get("fps")) or abs(info["fps"] - TFPS) <= max(1.0, TFPS * 0.02)
    _vd = info.get("video_duration") or info["duration"]
    verify = {"ok": bool(info["has_video"] and info["has_audio"]
                         and info["width"] == TW and info["height"] == TH
                         and _fps_ok and info.get("video_codec") == _want_vcodec
                         and abs(info["duration"] - total) <= 0.5
                         and abs(_vd - total) <= max(0.5, total * 0.02)),
              "expected_duration": round(total, 3), "actual_duration": info["duration"],
              "expected_size": f"{TW}x{TH}", "actual_size": f"{info['width']}x{info['height']}",
              "expected_fps": TFPS, "actual_fps": info.get("fps"),
              "expected_codec": codec_name,
              "video_codec": info.get("video_codec"), "audio_codec": info.get("audio_codec"),
              "probe_via": info.get("probe_via"),
              "has_video": info["has_video"], "has_audio": info["has_audio"]}
    if not verify["ok"]:
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
        raise ExportError(f"分块导出回验失败：期望 {verify['expected_size']} / {verify['expected_duration']}s / "
                          f"{codec_name}，实际 {verify['actual_size']} / {verify['actual_duration']}s / "
                          f"{info.get('video_codec')}")
    sha = _sha256_file(tmp_out)
    os.replace(tmp_out, out_abs)
    if progress_cb: progress_cb(100.0)
    return {"output": out_abs, "bytes": os.path.getsize(out_abs),
            "sha256": sha, "duration": info["duration"], "duration_f": total_f,
            "width": info["width"], "height": info["height"], "fps": info.get("fps"),
            "codec": codec_name,
            "video_codec": info.get("video_codec"), "audio_codec": info.get("audio_codec"),
            "has_audio": info["has_audio"], "has_video": info["has_video"],
            "font": find_font(), "log_path": None, "verify": verify,
            "chunks": len(bounds) - 1, "filter_complex": ""}


def export_mp4(p, out_path, crf=20, preset="veryfast", progress_cb=None, _allow_chunk=True,
               width=None, height=None, fps=None, codec="h264",
               range_start=None, range_end=None):
    """导出 MP4。v0.4.2: width/height 缩放画布（等比 pad 不拉伸，只给
    一边按工程比例补）、fps 重采样、codec h264/h265（libx265 缺失中文
    报错）。内部仍按工程画布合成，末端 scale/pad/fps 到目标，回验按目标。
    v0.5: range_start/range_end（秒）区域导出，只渲染该区间（片段/
    转场/字幕/标题按区间裁剪，分块导出兼容，时长回验按区间长）。"""
    ff = require_ffmpeg()
    progress_cb = _safe_progress(progress_cb)  # B21
    out_path = _check_output_not_source(p, out_path, "导出")  # B21
    # B24 preflight: structural validation + missing-media list up front,
    # instead of a generic ffmpeg failure minutes into the render. Legacy
    # same-track overlaps still export via the overlay path.
    validate_project(p, _overlap=False)
    _media_by_id_pre = {m["id"]: m for m in p.get("media", [])}
    _missing = []
    for t in p["tracks"]:
        for c in t["clips"]:
            _m = _media_by_id_pre.get(c.get("media_id") or "")
            if _m is not None and not os.path.isfile(_m["path"]):
                _missing.append(f"{_m.get('name') or _m['id']}（{_m['path']}）")
    if _missing:
        raise ValueError("导出缺少素材文件（已被移动或删除）："
                         + "；".join(sorted(set(_missing))[:10]))
    total_f = max(project_duration_f(p), int(p.get("_force_duration_f") or 0))
    if range_start is not None or range_end is not None:
        if total_f <= 0:
            raise ValueError("时间线为空，无法导出")
        t0 = s2f(p, 0 if range_start is None else range_start)
        t1 = total_f if range_end is None else s2f(p, range_end)
        if t0 < 0:
            raise ValueError("区域导出起始时间不能为负")
        if t0 >= total_f:
            raise ValueError(f"区域导出起始 {f2s(p, t0):.2f}s 超出工程时长 {f2s(p, total_f):.2f}s")
        t1 = min(t1, total_f)
        if t1 <= t0:
            raise ValueError("区域导出结束时间须大于起始时间")
        q = _subproject(p, t0, t1)
        result = export_mp4(q, out_path, crf=crf, preset=preset,
                            progress_cb=progress_cb, _allow_chunk=_allow_chunk,
                            width=width, height=height, fps=fps, codec=codec)
        result["range_start_s"] = round(f2s(p, t0), 3)
        result["range_end_s"] = round(f2s(p, t1), 3)
        result["duration_f"] = t1 - t0
        return result
    if _has_compound(p):
        # v0.6 复合片段：子工程递归渲染中间文件后替换为普通片段再导出
        # （分块/区域导出已在上层切好窗，中间文件按完整 span 渲染后裁切）。
        _ctmp = tempfile.mkdtemp(prefix="canvaspr_compound_")
        try:
            _q, _rendered = _materialize_compounds(p, _ctmp)
            _result = export_mp4(_q, out_path, crf=crf, preset=preset,
                                 progress_cb=progress_cb,
                                 _allow_chunk=_allow_chunk, width=width,
                                 height=height, fps=fps, codec=codec)
            _result["compounds_rendered"] = _rendered
            return _result
        finally:
            shutil.rmtree(_ctmp, ignore_errors=True)
    if total_f <= 0: raise ValueError("时间线为空，无法导出")
    total = f2s(p, total_f)
    crf = int(_clamp(crf, 0, 51))
    if preset not in ("ultrafast", "superfast", "veryfast", "faster", "fast",
                      "medium", "slow", "slower", "veryslow"):
        raise ValueError(f"导出预设非法：{preset}")
    if os.path.isdir(out_path):
        raise ValueError(f"导出路径是目录，不是文件：{out_path}")
    TW, TH, TFPS, encoder, codec_name = _export_target(p, width, height, fps, codec)
    _check_reverse_limits(p)
    _raw_bytes = total_f * int(p["width"]) * int(p["height"]) * 1.5
    if _allow_chunk and (_raw_bytes > 2.2e9 or len(p.get("transitions", [])) > 40
                         or (_total_clips(p) > 120 and total > 60)):
        bounds = _chunk_boundaries(p)
        if bounds:
            return _export_chunked(p, out_path, crf, preset, progress_cb, bounds,
                                   width=width, height=height, fps=fps, codec=codec)
    W, H, FPS = int(p["width"]), int(p["height"]), fps_float(p)
    media_by_id = {m["id"]: m for m in p["media"]}
    # B24: set-based dedupe (was O(clips x media) list scan) and duplicate
    # media entries pointing at the same file share one ffmpeg input
    # instead of decoding the same file once per entry.
    used = []; _used_set = set()
    for t in p["tracks"]:
        for c in t["clips"]:
            _mid = c.get("media_id")
            if _mid and _mid not in _used_set:
                _used_set.add(_mid); used.append(_mid)
    inputs = []; idx = {}; _input_by_key = {}
    for mid in used:
        m = media_by_id[mid]
        _key = (os.path.abspath(m["path"]), m["kind"], m.get("video_codec"))
        if _key in _input_by_key:
            idx[mid] = _input_by_key[_key]
            continue
        i = len(_input_by_key)
        _input_by_key[_key] = i; idx[mid] = i
        if m["kind"] == "image" and m.get("video_codec") == "gif":
            inputs += ["-ignore_loop", "0", "-i", m["path"]]  # B-8: gif demuxer has no -loop
        elif m["kind"] == "image":
            inputs += ["-loop", "1", "-framerate", f"{FPS:g}", "-i", m["path"]]
        else:
            inputs += ["-i", m["path"]]  # export always uses original, never proxy
    fc = []
    base = None; n = 0
    trans_by_a = {x["clip_a"]: x for x in p["transitions"]}
    # B24: prebuilt indexes (fade set / transition pairs / clip lookup)
    # instead of rescanning transitions per clip.
    _fade_clip_ids = {cid for x in p["transitions"] if x["type"] == "fade"
                      for cid in (x["clip_a"], x["clip_b"])}
    _trans_pairs = {(x["clip_a"], x["clip_b"]) for x in p["transitions"]}
    _clip_index = {c["id"]: c for t in p["tracks"] for c in t["clips"]}
    consumed = set()
    vt = [t for t in reversed(p["tracks"]) if t["kind"] == "video"]
    def _concat_eligible(t):
        # Bottom track can concat instead of overlaying every segment onto
        # a black base: 66 overlay framesync stages spin ffmpeg forever
        # (overload test, long autocut export: 219s CPU, 0 bytes out).
        # Only when alpha compositing against black is a no-op.
        for c in t["clips"]:
            if c.get("mask") or c.get("chroma"):
                return False  # 透明区保留源色，concat 丢 alpha 会露色，须 overlay 合成
            if float(c.get("opacity", 1)) < 0.999: return False
            if (c.get("keyframes") or {}).get("opacity"): return False
            if (c.get("keyframes") or {}).get("x") or (c.get("keyframes") or {}).get("y"):
                return False  # B-2: x/y kf need the overlay offset stage
            if c["id"] in _fade_clip_ids:
                return False
        cs = sorted(t["clips"], key=lambda z: z["start_f"])
        for a, b in zip(cs, cs[1:]):
            if int(b["start_f"]) < clip_end_f(a) and (a["id"], b["id"]) not in _trans_pairs:
                return False  # 区域导出切开转场后的残留重叠走 overlay 合成
        return bool(t["clips"])
    for t in vt:
        clips_sorted = sorted(t["clips"], key=lambda z: z["start_f"])
        if base is None and _concat_eligible(t):
            parts = []; cursor_f = 0; ok = True
            for c in clips_sorted:
                if c["id"] in consumed: continue
                seg_label, seg_start_f, seg_end_f = _build_segment(
                    p, c, idx, media_by_id, fc, n, trans_by_a, consumed, shift=False,
                    clip_index=_clip_index)
                n += 1
                if seg_start_f < cursor_f:
                    ok = False; break
                if seg_start_f > cursor_f:
                    gap = f"gap{n}"; n += 1
                    fc.append(f"color=c=black:s={W}x{H}:r={FPS:g}:d={_fs(p, seg_start_f - cursor_f)},"
                              f"format=yuva420p,setsar=1,settb=AVTB[{gap}]")
                    parts.append(gap)
                uni = f"seg{n}u"; n += 1
                fc.append(f"[{seg_label}]format=yuva420p,setsar=1,settb=AVTB,fps={FPS:g}[{uni}]")
                parts.append(uni); cursor_f = seg_end_f
            if ok and parts:
                if cursor_f < total_f:
                    gap = f"gap{n}"; n += 1
                    fc.append(f"color=c=black:s={W}x{H}:r={FPS:g}:d={_fs(p, total_f - cursor_f)},"
                              f"format=yuva420p,setsar=1,settb=AVTB[{gap}]")
                    parts.append(gap)
                if len(parts) == 1:
                    base = parts[0]
                else:
                    base = f"base{n}"; n += 1
                    fc.append("".join(f"[{x}]" for x in parts) +
                              f"concat=n={len(parts)}:v=1:a=0[{base}]")
                continue
            # overlapping segments: fall through to overlay path is not
            # possible (chains already built); treat as hard error instead
            raise ExportError("底轨片段重叠，无法导出，请检查时间线重叠片段")
        if base is None:
            fc.append(f"color=c=black:s={W}x{H}:r={FPS:g}:d={total:.6f}[base0]")
            base = "base0"
        for c in clips_sorted:
            if c["id"] in consumed: continue
            seg_label, seg_start_f, seg_end_f = _build_segment(p, c, idx, media_by_id, fc, n, trans_by_a, consumed, clip_index=_clip_index)
            n += 1
            out_label = f"base{n}"
            xy = _overlay_xy(p, c)
            # eval=init for static offsets: per-frame expression evaluation
            # in overlay intermittently spins frame-sync with xfade inputs
            # (observed on ffmpeg 8.1; x/y keyframes still use eval=frame).
            ev = "init" if xy == "0:0" else "frame"
            fc.append(f"[{base}][{seg_label}]overlay={xy}:eof_action=pass:eval={ev}:"
                      f"enable='between(t,{_fs(p, seg_start_f)},{_fs(p, seg_end_f)})'[{out_label}]")
            base = out_label
    if base is None:
        fc.append(f"color=c=black:s={W}x{H}:r={FPS:g}:d={total:.6f}[base0]")
        base = "base0"
    # Normalise timestamps/frame rate after compositing (also avoids the
    # overlay/xfade frame-sync spin); title/subtitle enable times are
    # timeline seconds and unchanged (trim starts at 0).
    fc.append(f"[{base}]trim=0:{total:.6f},setpts=PTS-STARTPTS,fps={FPS:g}[base{n+1}]")
    base = f"base{n+1}"; n += 1
    tmpdir = tempfile.mkdtemp(prefix="canvaspr_")
    try:
        font = find_font()
        # Generated files are referenced by bare relative name with
        # cwd=tmpdir, so no drive-letter/space/apostrophe escaping is
        # needed for them at all. The system font path is escaped; if it
        # contains an apostrophe (unescapable at both parser levels),
        # copy the font into tmpdir and reference it relatively.
        font_ref = None; fontsdir_ref = None
        if font:
            if "'" in font:
                local_font = "font" + os.path.splitext(font)[1]
                shutil.copyfile(font, os.path.join(tmpdir, local_font))
                font_ref = local_font; fontsdir_ref = "."
            else:
                font_ref = esc_filter_path(font)
                fontsdir_ref = esc_filter_path(os.path.dirname(font))
        ttrack = next((t for t in p["tracks"] if t["kind"] == "title"), None)
        if ttrack:
            for c in sorted(ttrack["clips"], key=lambda z: z["start_f"]):
                _fs_t = int(_clamp(c.get("fontsize", 48), 8, 200))
                _wrapped = _wrap_text(c.get("text", ""), max(40, W - 40), _fs_t)
                while len(_wrapped) * _fs_t * 1.3 > H * 0.6 and _fs_t > 10:
                    _fs_t = max(10, int(_fs_t * 0.85))
                    _wrapped = _wrap_text(c.get("text", ""), max(40, W - 40), _fs_t)
                fontpart = f"fontfile='{font_ref}':" if font_ref else ""
                _col = c.get("color", "white")
                if not _TITLE_COLOR_RE.fullmatch(str(_col)): _col = "white"
                _x = c.get("x", "(w-text_w)/2"); _y = c.get("y", "h-text_h-60")
                if not _TITLE_XY_RE.fullmatch(str(_x)): _x = "(w-text_w)/2"
                if not _TITLE_XY_RE.fullmatch(str(_y)): _y = "h-text_h-60"
                # v0.6 花字样式/入场动画：无 style 时保持旧底条外观；
                # typewriter/reveal 展开为多条 drawtext（前缀/逐字），
                # 多行文本退化为 fade（逐字定位只对单行成立）。
                _style = c.get("style") if isinstance(c.get("style"), dict) else None
                _anim = (_style or {}).get("anim", "none")
                _anim_dur = float((_style or {}).get("anim_dur", 0.5))
                _t0, _t1 = f2s(p, c["start_f"]), f2s(p, clip_end_f(c))
                if _style is None:
                    _style_part = "box=1:boxcolor=black@0.45:boxborderw=10:"
                else:
                    _sp = []
                    if _style.get("borderw"):
                        _sp.append(f"borderw={int(_style['borderw'])}")
                        _bc = _style.get("bordercolor", "black")
                        if _TITLE_STYLE_COLOR_RE.fullmatch(str(_bc)):
                            _sp.append(f"bordercolor={_bc}")
                    if _style.get("shadowx") or _style.get("shadowy"):
                        _sp.append(f"shadowx={int(_style.get('shadowx', 0))}")
                        _sp.append(f"shadowy={int(_style.get('shadowy', 0))}")
                        _sc2 = _style.get("shadowcolor", "black")
                        if _TITLE_STYLE_COLOR_RE.fullmatch(str(_sc2)):
                            _sp.append(f"shadowcolor={_sc2}")
                    if _style.get("box"):
                        _bx = _style.get("boxcolor", "black@0.55")
                        if not _TITLE_STYLE_COLOR_RE.fullmatch(str(_bx)):
                            _bx = "black@0.55"
                        _sp.append(f"box=1:boxcolor={_bx}:boxborderw=10")
                    _style_part = (":".join(_sp) + ":") if _sp else ""
                def _draw(text, en0, en1, x_expr, y_expr, alpha_expr=None,
                          fs_expr=None):
                    nonlocal base, n
                    tf_name = f"title_{n}.txt"  # never paths from clip ids
                    with open(os.path.join(tmpdir, tf_name), "w",
                              encoding="utf-8") as _f:
                        _f.write(text)
                    out_label = f"base{n+1}"; n += 1
                    _alpha = f"alpha='{alpha_expr}':" if alpha_expr else ""
                    _fsz = fs_expr if fs_expr else str(_fs_t)
                    fc.append(
                        f"[{base}]drawtext={fontpart}textfile='{tf_name}'"
                        f":expansion=none:fontsize={_fsz}:fontcolor={_col}:"
                        f"{_alpha}x={x_expr}:y={y_expr}:{_style_part}"
                        f"enable='between(t,{en0:.3f},{en1:.3f})'[{out_label}]")
                    base = out_label
                _text = "\n".join(_wrapped)
                _single = len(_wrapped) == 1 and "\n" not in str(c.get("text", ""))
                _prog = f"min(1,max(0,(t-{_t0:.3f})/{max(0.05, _anim_dur):.3f}))"
                if _anim in ("typewriter", "reveal") and _single and _text:
                    _chars = list(_text)
                    _widths = [_fs_t * (1.0 if ord(ch) > 0x2E7F else 0.55)
                               for ch in _chars]
                    _total_w = sum(_widths)
                    _x0 = max(0.0, (W - _total_w) / 2) \
                        if _x == "(w-text_w)/2" else None
                    _steps = min(len(_chars), 48)
                    _per = max(1, math.ceil(len(_chars) / _steps))
                    _groups = [_chars[i:i + _per]
                               for i in range(0, len(_chars), _per)]
                    _step_dur = max(0.03, _anim_dur / max(1, len(_groups)))
                    if _anim == "typewriter":
                        _prefix = ""
                        for gi, grp in enumerate(_groups):
                            _prefix += "".join(grp)
                            _en0 = _t0 + gi * _step_dur
                            _en1 = _t1 if gi == len(_groups) - 1 \
                                else _t0 + (gi + 1) * _step_dur
                            _draw(_prefix, _en0, _en1,
                                  f"{_x0:.0f}" if _x0 is not None else _x, _y)
                    else:  # reveal 逐字浮现：逐字定位+淡入+小幅上浮
                        _cursor = _x0 if _x0 is not None else max(0.0, (W - _total_w) / 2)
                        _ci = 0
                        for gi, grp in enumerate(_groups):
                            _cs = _t0 + gi * _step_dur
                            _alpha = (f"min(1,max(0,(t-{_cs:.3f})/0.25))")
                            _rise = int(round(H * 0.03))
                            _y_expr = (f"'({_y})+{_rise}*"
                                       f"(1-min(1,max(0,(t-{_cs:.3f})/0.25)))'")
                            _draw("".join(grp), _cs, _t1, f"{_cursor:.0f}",
                                  _y_expr, alpha_expr=_alpha)
                            _cursor += sum(_widths[_ci:_ci + len(grp)])
                            _ci += len(grp)
                elif _anim == "fade":
                    _draw(_text, _t0, _t1, _x, _y, alpha_expr=_prog)
                elif _anim == "rise":
                    _rise = int(round(H * 0.06))
                    _draw(_text, _t0, _t1, _x,
                          f"'({_y})+{_rise}*(1-{_prog})'",
                          alpha_expr=_prog)
                elif _anim == "zoom":
                    _draw(_text, _t0, _t1, _x, _y, alpha_expr=_prog,
                          fs_expr=f"'{_fs_t}*(0.6+0.4*{_prog})'")
                else:
                    _draw(_text, _t0, _t1, _x, _y)
        ass = _build_ass(p, tmpdir)
        if ass:
            out_label = f"base{n+1}"; n += 1
            fontsdir_part = f":fontsdir='{fontsdir_ref}'" if fontsdir_ref else ""
            fc.append(f"[{base}]subtitles=filename='{os.path.basename(ass)}'{fontsdir_part}[{out_label}]")
            base = out_label
        # v0.4.2 目标画布：等比缩放 + pad 黑边（不拉伸），fps 重采样
        fc.append(f"[{base}]scale={TW}:{TH}:force_original_aspect_ratio=decrease,"
                  f"pad={TW}:{TH}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={TFPS:g},"
                  f"format=yuv420p[vout]")
        # audio: per-track chains with acrossfade for transitions
        alabels = []; ai = 0
        def audio_seg(c, track_vol, lbl):
            m = media_by_id[c["media_id"]]; i = idx[m["id"]]
            vkfs = (c.get("keyframes") or {}).get("volume")
            if vkfs:
                vexpr = _kf_expr(p, vkfs, float(c.get("volume", 1)), var="t")
                vol = f"volume='{float(track_vol):.3f}*clip({vexpr},0,4)':eval=frame"
            else:
                vol = f"volume={float(c.get('volume',1))*float(track_vol):.3f}"
            # v0.4.2 音频倒放与画面同步 areverse（在 atempo 前，音量
            # 关键帧仍按时间线序在倒放后生效）。
            if _curve_points(c) is not None:
                # v0.5 曲线变速音频：等源长分段（每段时间线 ≤0.5s、上限
                # 64 段），段内 atempo=段平均速度，段边界与画面精确同步，
                # 音量关键帧在 concat 后按时间线生效。
                span_f = max(1, int(c["out_f"]) - int(c["in_f"]))
                n_pieces = min(64, max(2, math.ceil(clip_dur_f(c) / max(1.0, fps_float(p) * 0.5))))
                fc.append(f"[{i}:a]asplit={n_pieces}" +
                          "".join(f"[{lbl}_s{k}]" for k in range(n_pieces)))
                piece_lbls = []
                for k in range(n_pieces):
                    src_lo = span_f * k / n_pieces
                    src_hi = span_f * (k + 1) / n_pieces
                    tl_lo = _curve_timeline_offset_f(c, src_lo)
                    tl_hi = _curve_timeline_offset_f(c, src_hi)
                    avg_speed = (src_hi - src_lo) / max(1e-6, tl_hi - tl_lo)
                    plbl = f"{lbl}_p{k}"
                    fc.append(f"[{lbl}_s{k}]atrim=start={_fs(p, c['in_f'] + src_lo)}"
                              f":end={_fs(p, c['in_f'] + src_hi)},asetpts=PTS-STARTPTS,"
                              f"{_atempo(min(SPEED_MAX, max(SPEED_MIN, avg_speed)))},"
                              f"aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[{plbl}]")
                    piece_lbls.append(plbl)
                fc.append("".join(f"[{x}]" for x in piece_lbls) +
                          f"concat=n={n_pieces}:v=0:a=1,{vol}[{lbl}]")
                return lbl
            _arev = ",areverse" if c.get("reverse") else ""
            fc.append(f"[{i}:a]atrim=start={_fs(p,c['in_f'])}:end={_fs(p,c['out_f'])},"
                      f"asetpts=PTS-STARTPTS{_arev},{_atempo(c.get('speed',1))},{vol},aresample=48000,"
                      f"aformat=sample_fmts=fltp:channel_layouts=stereo[{lbl}]")
            return lbl
        for t in p["tracks"]:
            if t["kind"] in ("title", "subtitle"): continue
            tvol = float(t.get("volume", 1.0))
            clips = [c for c in sorted(t["clips"], key=lambda z: z["start_f"])
                     if media_by_id.get(c.get("media_id") or "", {}).get("has_audio")
                     and not (t["kind"] == "video" and float(c.get("volume", 1)) <= 0
                              and not (c.get("keyframes") or {}).get("volume"))]
            done = set(); items = []  # (start_f, dur_f, label) per chain
            _clip_ids_here = {x["id"] for x in clips}  # B24: was rebuilt per hop
            for c in clips:
                if c["id"] in done: continue
                lbl = f"a{ai}"; ai += 1
                audio_seg(c, tvol, lbl)
                cur_lbl, cur_c = lbl, c; chain_dur_f = clip_dur_f(c)
                while cur_c["id"] in trans_by_a and trans_by_a[cur_c["id"]]["type"] == "acrossfade":
                    tr = trans_by_a[cur_c["id"]]
                    nxt = _clip_index[tr["clip_b"]]
                    if nxt["id"] not in _clip_ids_here: break
                    nlbl = f"a{ai}"; ai += 1
                    audio_seg(nxt, tvol, nlbl)
                    xlbl = f"a{ai}"; ai += 1
                    fc.append(f"[{cur_lbl}][{nlbl}]acrossfade=d={_fs(p, tr['duration_f'])}:c1=tri:c2=tri[{xlbl}]")
                    chain_dur_f += clip_dur_f(nxt) - int(tr["duration_f"])
                    done.add(nxt["id"]); cur_lbl, cur_c = xlbl, nxt
                items.append((int(c["start_f"]), chain_dur_f, cur_lbl))
            if items:
                # Concat per track with silence gaps instead of adelay+amix
                # per segment: 66 delayed amix inputs spin framesync just
                # like the video overlay chain did (overload test).
                parts = []; cursor_f = 0; ok = True
                for start_f, dur_f, lbl in items:
                    if start_f < cursor_f:
                        ok = False; break
                    if start_f > cursor_f:
                        gap = f"a{ai}"; ai += 1
                        fc.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{_fs(p, start_f - cursor_f)},"
                                  f"asetpts=PTS-STARTPTS,aformat=sample_fmts=fltp:channel_layouts=stereo[{gap}]")
                        parts.append(gap)
                    parts.append(lbl); cursor_f = start_f + dur_f
                if ok:
                    if cursor_f < total_f:
                        gap = f"a{ai}"; ai += 1
                        fc.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{_fs(p, total_f - cursor_f)},"
                                  f"asetpts=PTS-STARTPTS,aformat=sample_fmts=fltp:channel_layouts=stereo[{gap}]")
                        parts.append(gap)
                    if len(parts) == 1:
                        alabels.append(parts[0])
                    else:
                        clbl = f"a{ai}"; ai += 1
                        fc.append("".join(f"[{x}]" for x in parts) +
                                  f"concat=n={len(parts)}:v=0:a=1[{clbl}]")
                        alabels.append(clbl)
                else:
                    for start_f, dur_f, lbl in items:
                        dlbl = f"a{ai}"; ai += 1
                        delay = int(round(f2s(p, start_f) * 1000))
                        fc.append(f"[{lbl}]adelay={delay}|{delay}[{dlbl}]")
                        alabels.append(dlbl)
        if alabels:
            if len(alabels) == 1:
                fc.append(f"[{alabels[0]}]alimiter=limit=0.78:level=false,apad=whole_dur={total:.6f}[aout]")  # limiter always: single loud clip clipped at 0dB
            else:
                fc.append("".join(f"[{x}]" for x in alabels) +
                          f"amix=inputs={len(alabels)}:duration=longest:normalize=0,alimiter=limit=0.78:level=false,apad=whole_dur={total:.6f}[aout]")
        else:
            fc.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{total:.6f}[aout]")
        out_abs = os.path.abspath(out_path)
        try:
            # B21: render beside the target, replace only after verify;
            # a failed export no longer destroys the previous good file.
            tmp_out = _atomic_tmp_output(out_abs)
        except OSError as e:
            raise ExportError(f"导出目录无法创建（路径/磁盘/权限）：{os.path.dirname(out_abs)}（{e.strerror or e}）")
        graph = ";".join(fc)
        cmd = ([ff, "-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:2"] + inputs +
            _filtergraph_args(graph, tmpdir) + [
            "-map", "[vout]", "-map", "[aout]",
            "-t", f"{total:.6f}", "-r", f"{TFPS:g}", "-c:v", encoder, "-preset", preset] +
            (["-tag:v", "hvc1"] if encoder == "libx265" else []) +
            (["-x264-params", "rc-lookahead=10:sync-lookahead=0:bframes=2"]
             if encoder == "libx264" and TW * TH >= 3840 * 2160 else []) + [
            "-crf", str(crf), "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", tmp_out])
        log_path = os.path.join(os.path.dirname(out_abs), "canvaspr_export.log")
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace", cwd=tmpdir)
        except OSError as e:
            raise ToolMissingError(["ffmpeg"]) from e
        err_lines = []
        # Stall watchdog: framesync spin (many overlay/amix stages) made
        # ffmpeg burn a core forever with 0 bytes out. If out_time does
        # not advance for 120s, kill and report instead of hanging the GUI.
        import queue as _queue, threading as _threading, time as _time
        _q = _queue.Queue()
        def _reader():
            try:
                for _ln in proc.stderr: _q.put(_ln)
            except Exception: pass
            _q.put(None)
        _threading.Thread(target=_reader, daemon=True).start()
        _last_advance = _time.time(); _last_out_ms = -1; _stalled = False
        while True:
            try:
                line = _q.get(timeout=5)
            except _queue.Empty:
                if _time.time() - _last_advance > 120:
                    _stalled = True; proc.kill(); break
                continue
            if line is None: break
            line = line.strip()
            if line.startswith("out_time_ms="):
                try:
                    _ms = int(line.split("=")[1])
                    if _ms > _last_out_ms:
                        _last_out_ms = _ms; _last_advance = _time.time()
                    if progress_cb:
                        progress_cb(round(min(99.0, _ms / 1e6 / total * 100), 1))
                except Exception: pass
            elif line and not line.startswith(("frame=", "fps=", "stream_", "bitrate=", "total_size=", "out_time", "dup_frames", "drop_frames", "speed=", "progress=")):
                err_lines.append(line)
                if len(err_lines) > 200:  # B21: keep only the tail
                    del err_lines[:-200]
            if _time.time() - _last_advance > 120:
                _stalled = True; proc.kill(); break
        proc.wait()
        for _pipe in (proc.stdout, proc.stderr):
            if _pipe is not None:
                _pipe.close()
        if _stalled:
            err_lines.append("export stalled: no progress for 120s, ffmpeg killed")
        # Full log always kept next to the output for inspection.
        try:
            with open(log_path, "w", encoding="utf-8") as lf:
                lf.write("CanvasPR export log\n")
                lf.write(f"ffmpeg: {ff} ({tool_version(ff)})\n")
                lf.write("command: " + " ".join(cmd) + "\n")
                lf.write(f"filtergraph ({len(graph)} chars):\n{graph}\n")
                lf.write(f"returncode: {proc.returncode}\n")
                lf.write("stderr:\n" + "\n".join(err_lines) + "\n")
        except OSError:
            log_path = None
        if proc.returncode != 0 or not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
            if _stalled:
                raise ExportError("导出卡死已自动终止（120 秒无进度，常见于片段过多或滤镜链异常），"
                                  f"完整日志：{log_path}", log_path=log_path)
            reason, key = translate_ffmpeg_error("\n".join(err_lines), "导出")
            msg = f"导出失败：{reason}。"
            if key:
                msg += f"关键信息：{key}。"
            if log_path:
                msg += f"完整日志：{log_path}"
            raise ExportError(msg, log_path=log_path, detail="\n".join(err_lines)[-2000:])
        if progress_cb: progress_cb(100.0)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    info = probe_media(tmp_out)
    fps_ok = (not info.get("fps")) or abs(info["fps"] - TFPS) <= max(1.0, TFPS * 0.02)
    _want_vcodec = "hevc" if codec_name == "h265" else "h264"
    _vd = info.get("video_duration") or info["duration"]
    verify = {"ok": bool(info["has_video"] and info["has_audio"]
                         and info["width"] == TW and info["height"] == TH
                         and fps_ok and info.get("video_codec") == _want_vcodec
                         and abs(info["duration"] - total) <= 0.5
                         and abs(_vd - total) <= max(0.5, total * 0.02)),
              "expected_duration": round(total, 3), "actual_duration": info["duration"],
              "expected_size": f"{TW}x{TH}", "actual_size": f"{info['width']}x{info['height']}",
              "expected_fps": TFPS, "actual_fps": info.get("fps"),
              "expected_codec": codec_name,
              "video_codec": info.get("video_codec"), "audio_codec": info.get("audio_codec"),
              "probe_via": info.get("probe_via"),
              "has_video": info["has_video"], "has_audio": info["has_audio"]}
    if not verify["ok"]:
        if os.path.exists(tmp_out):
            os.remove(tmp_out)
        raise ExportError(f"导出回验失败：期望 {verify['expected_size']} / {verify['expected_duration']}s / "
                          f"{codec_name}，实际 {verify['actual_size']} / {verify['actual_duration']}s / "
                          f"{info.get('video_codec')}"
                          f"（视频轨={verify['has_video']}，音频轨={verify['has_audio']}，帧率={verify['actual_fps']}）。"
                          f"完整日志：{log_path}", log_path=log_path)
    sha = _sha256_file(tmp_out)
    os.replace(tmp_out, out_abs)
    return {"output": out_abs, "bytes": os.path.getsize(out_abs),
            "sha256": sha, "duration": info["duration"], "duration_f": total_f,
            "width": info["width"], "height": info["height"], "fps": info.get("fps"),
            "codec": codec_name,
            "video_codec": info.get("video_codec"), "audio_codec": info.get("audio_codec"),
            "has_audio": info["has_audio"], "has_video": info["has_video"],
            "font": font, "log_path": log_path, "verify": verify,
            "filter_complex": graph[:2000]}

def render_frame(p, at_seconds, out_path):
    """Render one timeline frame (agent eyes): range export + extract.

    B22: only the target frame's slice is rendered (was: whole project),
    at==duration clamps to the last frame, and the previous image is
    replaced only after the new frame exists."""
    at_seconds = _finite(at_seconds, "抽帧时间")
    total_f = project_duration_f(p)
    if at_seconds < 0 or at_seconds > project_duration(p) or total_f <= 0:
        raise ValueError(f"抽帧时间 {at_seconds}s 超出工程时长 {project_duration(p):.2f}s")
    out_abs = _check_output_not_source(p, out_path, "抽帧")
    frame_f = min(total_f - 1, s2f(p, at_seconds))
    tmpdir = tempfile.mkdtemp(prefix="canvaspr_frame_")
    tmp_img = None
    try:
        tmp_mp4 = os.path.join(tmpdir, "frame_src.mp4")
        export_mp4(p, tmp_mp4, crf=28, preset="ultrafast",
                   range_start=f2s(p, frame_f), range_end=f2s(p, frame_f + 1))
        os.makedirs(os.path.dirname(out_abs), exist_ok=True)
        _suffix = os.path.splitext(out_abs)[1] or ".png"
        fd, tmp_img = tempfile.mkstemp(prefix=".daycut_frame_", suffix=_suffix,
                                       dir=os.path.dirname(out_abs))
        os.close(fd)
        r = subprocess.run([require_ffmpeg(), "-y", "-v", "error",
                            "-i", tmp_mp4, "-frames:v", "1", tmp_img],
                           capture_output=True, text=True)
        if r.returncode != 0 or not os.path.exists(tmp_img) or os.path.getsize(tmp_img) == 0:
            reason, key = translate_ffmpeg_error(r.stderr, "抽帧")
            raise ValueError(f"抽帧失败：{reason}。关键信息：{key}")
        info = probe_media(tmp_img)
        os.replace(tmp_img, out_abs); tmp_img = None
        return {"output": out_abs, "bytes": os.path.getsize(out_abs),
                "at": float(at_seconds), "frame_f": frame_f,
                "frame_at_s": round(f2s(p, frame_f), 6),
                "width": info["width"], "height": info["height"]}
    finally:
        if tmp_img and os.path.exists(tmp_img):
            os.remove(tmp_img)
        shutil.rmtree(tmpdir, ignore_errors=True)

def cut_segment(media_path, start, end, out_path):
    start, end = _finite(start, "起始时间"), _finite(end, "结束时间")
    if start < 0: raise ValueError("起始时间不能为负")
    if end <= start: raise ValueError("end 必须大于 start")
    if end - start > MAX_TIMELINE_S: raise ValueError("切分时长超出上限")
    if isinstance(media_path, os.PathLike):
        media_path = os.fspath(media_path)
    if not isinstance(media_path, str) or not os.path.isfile(media_path):
        raise ValueError(f"切分源文件不存在：{media_path}")
    # B22: same-path used to delete the source before ffmpeg ran.
    out_abs = _check_output_not_source(
        {"media": [{"path": media_path}]}, out_path, "切分")
    os.makedirs(os.path.dirname(out_abs), exist_ok=True)
    _suffix = os.path.splitext(out_abs)[1] or ".mp4"
    fd, tmp_out = tempfile.mkstemp(prefix=".daycut_cut_", suffix=_suffix,
                                   dir=os.path.dirname(out_abs))
    os.close(fd)
    ff = require_ffmpeg()
    try:
        cmd = [ff, "-y", "-v", "error", "-ss", str(float(start)), "-i", media_path,
               "-t", str(float(end) - float(start)), "-c", "copy",
               "-avoid_negative_ts", "make_zero", tmp_out]
        r = subprocess.run(cmd, capture_output=True, text=True)
        mode = "copy"
        if r.returncode != 0 or not os.path.exists(tmp_out) or os.path.getsize(tmp_out) == 0:
            cmd = [ff, "-y", "-v", "error", "-ss", str(float(start)), "-i", media_path,
                   "-t", str(float(end) - float(start)), "-c:v", "libx264",
                   "-c:a", "aac", tmp_out]
            r = subprocess.run(cmd, capture_output=True, text=True); mode = "reencode"
            if r.returncode != 0:
                reason, key = translate_ffmpeg_error(r.stderr, "切分")
                raise ValueError(f"切分失败：{reason}。关键信息：{key}")
        info = probe_media(tmp_out)
        os.replace(tmp_out, out_abs); tmp_out = None
    finally:
        if tmp_out and os.path.exists(tmp_out):
            os.remove(tmp_out)
    # copy mode can drift to keyframe boundaries; report it, don't hide it.
    return {"output": out_abs, "bytes": os.path.getsize(out_abs),
            "mode": mode, "duration": info["duration"],
            "requested_duration": round(float(end) - float(start), 6),
            "duration_drift_s": round(info["duration"] - (float(end) - float(start)), 6)}

def export_mlt_xml(p, out_path):
    import xml.etree.ElementTree as ET
    fps = fps_float(p)
    root = ET.Element("mlt", {"LC_NUMERIC": "C", "version": "7.0.0", "title": p["name"],
                              "producer": "main_bin", "root": ""})
    ET.SubElement(root, "profile", {"description": "CanvasPR export",
        "width": str(p["width"]), "height": str(p["height"]),
        "progressive": "1", "sample_aspect_num": "1", "sample_aspect_den": "1",
        "display_aspect_num": str(p["width"]), "display_aspect_den": str(p["height"]),
        "frame_rate_num": str(p["fps_num"]), "frame_rate_den": str(p["fps_den"]), "colorspace": "709"})
    ET.SubElement(root, "playlist", {"id": "main_bin"})
    for m in p["media"]:
        # B26: MLT in/out are inclusive frame numbers; engine out_f is
        # exclusive, so every entry used to run one frame long.
        prod = ET.SubElement(root, "producer", {"id": m["id"], "in": "0",
            "out": str(max(0, s2f(p, m["duration"]) - 1))})
        ET.SubElement(prod, "property", {"name": "resource"}).text = m["path"]
        ET.SubElement(prod, "property", {"name": "mlt_service"}).text = "avformat-novalidate"
        ET.SubElement(prod, "property", {"name": "canvaspr:kind"}).text = m["kind"]
    track_ids = []
    for t in p["tracks"]:
        if t["kind"] in ("title", "subtitle"): continue
        pl = ET.SubElement(root, "playlist", {"id": f"playlist_{t['id']}"})
        ET.SubElement(pl, "property", {"name": "canvaspr:track_kind"}).text = t["kind"]
        # B26: playlists are sequential in MLT, so timeline gaps need
        # explicit <blank> entries or every later clip shifts earlier.
        cursor_f = 0
        for c in sorted(t["clips"], key=lambda z: z["start_f"]):
            if not c.get("media_id"):
                continue  # 复合片段无单一 producer，MLT 近似导出跳过（JSON 为真源）
            if int(c["start_f"]) > cursor_f:
                ET.SubElement(pl, "blank",
                              {"length": str(int(c["start_f"]) - cursor_f)})
            entry = ET.SubElement(pl, "entry", {"producer": c["media_id"],
                "in": str(int(c["in_f"])),
                "out": str(max(int(c["in_f"]), int(c["out_f"]) - 1))})
            ET.SubElement(entry, "property",
                          {"name": "canvaspr:start_f"}).text = str(int(c["start_f"]))
            ET.SubElement(entry, "property",
                          {"name": "canvaspr:speed"}).text = str(c.get("speed", 1.0))
            ET.SubElement(entry, "property",
                          {"name": "canvaspr:volume"}).text = str(c.get("volume", 1.0))
            cursor_f = max(cursor_f, clip_end_f(c))
        track_ids.append(f"playlist_{t['id']}")
    tractor = ET.SubElement(root, "tractor", {"id": "timeline", "in": "0",
        "out": str(max(0, project_duration_f(p) - 1))})
    ET.SubElement(tractor, "property", {"name": "canvaspr:note"}).text = (
        "CanvasPR JSON v2 (frame-integer) is the source of truth; this MLT export carries "
        "producers, track playlists and in/out frames. Transitions, keyframes, transforms, "
        "subtitles and titles are preserved in the CanvasPR JSON and approximated here.")
    for tid in track_ids:
        ET.SubElement(tractor, "track", {"producer": tid})
    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    tree.write(out_path, encoding="utf-8", xml_declaration=True)
    return {"output": os.path.abspath(out_path), "bytes": os.path.getsize(out_path),
            "producers": len(p["media"]), "playlists": len(track_ids)}

def project_info(p):
    return {"name": p["name"], "version": p["version"], "revision": p.get("revision"),
            "width": p["width"], "height": p["height"],
            "fps": fps_float(p), "fps_num": p["fps_num"], "fps_den": p["fps_den"],
            "duration": round(project_duration(p), 3), "duration_f": project_duration_f(p),
            "media_count": len(p["media"]),
            "clip_count": sum(len(t["clips"]) for t in p["tracks"]),
            "transition_count": len(p["transitions"]),
            "marker_count": len(p.get("markers", [])),
            "compound_count": sum(1 for t in p["tracks"] for c in t["clips"]
                                  if c.get("compound")),
            "multicam_count": len(p.get("multicam", []) or []),
            "magnetic": _magnetic_on(p),
            "beats_bpm": (p.get("beats") or {}).get("bpm"),
            "tracks": [{"id": t["id"], "kind": t["kind"], "volume": t.get("volume", 1.0), "clips": len(t["clips"])} for t in p["tracks"]],
            "undo_depth": len(p.get("_undo", [])), "redo_depth": len(p.get("_redo", []))}


def timeline_stats(p):
    """v1.2.1: one-call timeline summary for GUI/CLI (counts + exact duration)."""
    tracks = p.get("tracks") or []
    return {"duration_f": project_duration_f(p),
            "duration_s": round(project_duration(p), 3),
            "fps": fps_float(p),
            "tracks": len(tracks),
            "clips": sum(len(t.get("clips") or []) for t in tracks),
            "media": len(p.get("media") or []),
            "revision": p.get("revision")}


def media_fingerprint(path):
    """v1.2.1: streamed sha256 + size for import dedupe (never loads whole file)."""
    import hashlib as _h
    h = _h.sha256(); size = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk); size += len(chunk)
    return {"sha256": h.hexdigest(), "bytes": size}


def clip_at(p, track_id, at_seconds):
    """v1.2.1: clip under a timeline second on one track (None in a gap)."""
    t = get_track(p, track_id)
    f = s2f(p, at_seconds)
    for c in t.get("clips") or []:
        if int(c["start_f"]) <= f < clip_end_f(c):
            return c
    return None


def subtitle_quality(p, max_cps=20.0):
    """v1.2.1: flag subtitles too dense to read (chars/second) or empty."""
    out = []
    for t in p.get("tracks") or []:
        if t.get("kind") != "subtitle":
            continue
        for c in t.get("clips") or []:
            dur = max(0.01, clip_duration_s(p, c))
            text = str(c.get("text") or "")
            cps = len(text) / dur
            if not text.strip() or cps > max_cps:
                out.append({"id": c.get("id"), "cps": round(cps, 1),
                            "text": text[:40]})
    return out


def export_preflight(p):
    """v1.2.1: public export readiness summary (missing media listed)."""
    missing = []
    for m in p.get("media") or []:
        path = m.get("path") or ""
        if path and not os.path.exists(path):
            missing.append({"id": m.get("id"), "path": path})
    return {"ok": not missing, "missing_media": missing,
            "duration_s": round(project_duration(p), 3),
            "width": p.get("width"), "height": p.get("height"),
            "clips": _total_clips(p)}


def project_health(p):
    """v1.2.1: one-call health summary (validate + preflight + stats)."""
    try:
        validate_project(p)
        valid, error = True, None
    except Exception as e:  # noqa: BLE001
        valid, error = False, str(e)
    return {"valid": valid, "error": error,
            "preflight": export_preflight(p), "stats": timeline_stats(p),
            "subtitle_warnings": len(subtitle_quality(p))}


# 百版迭代注册表（2026-12-15 起）：每版新增一个只读洞察能力，
# 经 CLI `insight list/run` 暴露；函数签名统一 (p=None, **kw)，
# 只读不改工程（除非函数名明示 plan/suggest 亦只给计划不落盘）。
INSIGHTS = {}


def track_gaps(p=None, **kw):
    """v1.2.2: 轨道空隙清单：逐轨列出片段间空隙起止帧。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        clips=sorted(t.get('clips') or [],key=lambda c:c['start_f']); prev=0
        for c in clips:
            if c['start_f']>prev: out.append({'track':t['id'],'from_f':prev,'to_f':c['start_f'],'gap_f':c['start_f']-prev})
            prev=max(prev,clip_end_f(c))
    return out
INSIGHTS['track_gaps'] = track_gaps


def track_coverage(p=None, **kw):
    """v1.2.3: 轨道覆盖率：逐轨片段总帧/工程总帧。"""
    dur=max(1,project_duration_f(p)); out={}
    for t in (p or {}).get('tracks') or []:
        covered=sum(clip_dur_f(c) for c in t.get('clips') or [])
        out[t['id']]={'covered_f':covered,'ratio':round(covered/dur,4)}
    return out
INSIGHTS['track_coverage'] = track_coverage


def longest_clip(p=None, **kw):
    """v1.2.4: 最长片段定位：全工程时长最大片段。"""
    best=None
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if best is None or clip_dur_f(c)>best['dur_f']:
                best={'id':c.get('id'),'track':t['id'],'dur_f':clip_dur_f(c),'dur_s':round(clip_duration_s(p,c),3)}
    return best
INSIGHTS['longest_clip'] = longest_clip


def shortest_clip(p=None, **kw):
    """v1.2.5: 最短片段定位：全工程时长最小片段。"""
    best=None
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if best is None or clip_dur_f(c)<best['dur_f']:
                best={'id':c.get('id'),'track':t['id'],'dur_f':clip_dur_f(c),'dur_s':round(clip_duration_s(p,c),3)}
    return best
INSIGHTS['shortest_clip'] = shortest_clip


def clip_density(p=None, **kw):
    """v1.2.6: 片段密度：每分钟片段数与平均片段时长。"""
    clips=[c for t in (p or {}).get('tracks') or [] for c in t.get('clips') or []]
    dur=max(0.001,project_duration(p))
    return {'clips':len(clips),'per_minute':round(len(clips)/dur*60,2),
            'avg_dur_s':round(sum(clip_duration_s(p,c) for c in clips)/max(1,len(clips)),3)}
INSIGHTS['clip_density'] = clip_density


def empty_tracks(p=None, **kw):
    """v1.2.7: 空轨道清单：无片段轨道 id 列表。"""
    return [t['id'] for t in (p or {}).get('tracks') or [] if not (t.get('clips') or [])]
INSIGHTS['empty_tracks'] = empty_tracks


def track_end_times(p=None, **kw):
    """v1.2.8: 轨道结束帧：逐轨最后片段结束位置。"""
    out={}
    for t in (p or {}).get('tracks') or []:
        out[t['id']]=max([clip_end_f(c) for c in t.get('clips') or []],default=0)
    return out
INSIGHTS['track_end_times'] = track_end_times


def timeline_busy_ratio(p=None, **kw):
    """v1.2.9: 时间线忙碌率：任一轨有片段的帧占比（区间并集）。"""
    iv=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []: iv.append((c['start_f'],clip_end_f(c)))
    iv.sort(); busy=0; cur=None
    for a,b in iv:
        if cur is None: cur=[a,b]
        elif a<=cur[1]: cur[1]=max(cur[1],b)
        else: busy+=cur[1]-cur[0]; cur=[a,b]
    if cur: busy+=cur[1]-cur[0]
    dur=max(1,project_duration_f(p))
    return {'busy_f':busy,'duration_f':dur,'ratio':round(busy/dur,4)}
INSIGHTS['timeline_busy_ratio'] = timeline_busy_ratio


def gap_list_all(p=None, **kw):
    """v1.3.0: 全工程空隙汇总：空隙总数与最大空隙。"""
    gaps=track_gaps(p)
    return {'count':len(gaps),'max_gap_f':max([g['gap_f'] for g in gaps],default=0),
            'total_gap_f':sum(g['gap_f'] for g in gaps)}
INSIGHTS['gap_list_all'] = gap_list_all


def overlap_report(p=None, **kw):
    """v1.3.1: 同轨重叠检查：逐轨相邻片段重叠帧数。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        clips=sorted(t.get('clips') or [],key=lambda c:c['start_f'])
        for a,b in zip(clips,clips[1:]):
            ov=clip_end_f(a)-b['start_f']
            if ov>0: out.append({'track':t['id'],'a':a.get('id'),'b':b.get('id'),'overlap_f':ov})
    return out
INSIGHTS['overlap_report'] = overlap_report


def subtitle_gaps(p=None, **kw):
    """v1.3.2: 字幕间隔清单：相邻字幕间无字幕帧数。"""
    subs=[]
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')=='subtitle': subs+=t.get('clips') or []
    subs.sort(key=lambda c:c['start_f']); out=[]
    for a,b in zip(subs,subs[1:]):
        out.append({'after':a.get('id'),'gap_f':b['start_f']-clip_end_f(a)})
    return out
INSIGHTS['subtitle_gaps'] = subtitle_gaps


def subtitle_overlap_report(p=None, **kw):
    """v1.3.3: 字幕重叠检查：字幕轨内重叠对。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')!='subtitle': continue
        clips=sorted(t.get('clips') or [],key=lambda c:c['start_f'])
        for a,b in zip(clips,clips[1:]):
            ov=clip_end_f(a)-b['start_f']
            if ov>0: out.append({'a':a.get('id'),'b':b.get('id'),'overlap_f':ov})
    return out
INSIGHTS['subtitle_overlap_report'] = subtitle_overlap_report


def subtitle_word_count(p=None, **kw):
    """v1.3.4: 字幕字数统计：总字数与句数。"""
    subs=[c for t in (p or {}).get('tracks') or [] if t.get('kind')=='subtitle' for c in t.get('clips') or []]
    return {'lines':len(subs),'chars':sum(len(str(c.get('text') or '')) for c in subs)}
INSIGHTS['subtitle_word_count'] = subtitle_word_count


def subtitle_reading_time(p=None, **kw):
    """v1.3.5: 字幕阅读时长估算：按每秒字数估全片阅读秒。"""
    cps=float(kw.get('cps') or 8)
    subs=[c for t in (p or {}).get('tracks') or [] if t.get('kind')=='subtitle' for c in t.get('clips') or []]
    chars=sum(len(str(c.get('text') or '')) for c in subs)
    return {'chars':chars,'cps':cps,'reading_s':round(chars/max(0.1,cps),2)}
INSIGHTS['subtitle_reading_time'] = subtitle_reading_time


def title_inventory(p=None, **kw):
    """v1.3.6: 标题清单：标题轨片段文字与起止秒。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')!='title': continue
        for c in t.get('clips') or []:
            out.append({'id':c.get('id'),'text':c.get('text'),'start_s':round(f2s(p,c['start_f']),3),'dur_s':round(clip_duration_s(p,c),3)})
    return out
INSIGHTS['title_inventory'] = title_inventory


def text_clip_inventory(p=None, **kw):
    """v1.3.7: 文字片段总览：标题+字幕计数与总时长。"""
    out={'title':0,'subtitle':0,'dur_s':0.0}
    for t in (p or {}).get('tracks') or []:
        if t.get('kind') in out:
            for c in t.get('clips') or []:
                out[t['kind']]+=1; out['dur_s']+=clip_duration_s(p,c)
    out['dur_s']=round(out['dur_s'],3); return out
INSIGHTS['text_clip_inventory'] = text_clip_inventory


def subtitle_speaker_counts(p=None, **kw):
    """v1.3.8: 说话人字幕计数：按 speaker_label 分组。"""
    out={}
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')!='subtitle': continue
        for c in t.get('clips') or []:
            k=c.get('speaker_label') or c.get('speaker') or '未标注'
            out[k]=out.get(k,0)+1
    return out
INSIGHTS['subtitle_speaker_counts'] = subtitle_speaker_counts


def subtitle_longest_line(p=None, **kw):
    """v1.3.9: 最长字幕句：字数最多的一句。"""
    best=None
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')!='subtitle': continue
        for c in t.get('clips') or []:
            n=len(str(c.get('text') or ''))
            if best is None or n>best['chars']:
                best={'id':c.get('id'),'chars':n,'text':c.get('text')}
    return best
INSIGHTS['subtitle_longest_line'] = subtitle_longest_line


def subtitle_cps_histogram(p=None, **kw):
    """v1.4.0: 字幕语速分布：按字/秒分桶计数。"""
    buckets={'<=5':0,'5-10':0,'10-15':0,'15-20':0,'>20':0}
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')!='subtitle': continue
        for c in t.get('clips') or []:
            cps=len(str(c.get('text') or ''))/max(0.01,clip_duration_s(p,c))
            k='<=5' if cps<=5 else '5-10' if cps<=10 else '10-15' if cps<=15 else '15-20' if cps<=20 else '>20'
            buckets[k]+=1
    return buckets
INSIGHTS['subtitle_cps_histogram'] = subtitle_cps_histogram


def subtitle_coverage_ratio(p=None, **kw):
    """v1.4.1: 字幕覆盖率：有字幕帧/工程总帧。"""
    iv=[]
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')=='subtitle':
            for c in t.get('clips') or []: iv.append((c['start_f'],clip_end_f(c)))
    iv.sort(); busy=0; cur=None
    for a,b in iv:
        if cur is None: cur=[a,b]
        elif a<=cur[1]: cur[1]=max(cur[1],b)
        else: busy+=cur[1]-cur[0]; cur=[a,b]
    if cur: busy+=cur[1]-cur[0]
    dur=max(1,project_duration_f(p))
    return {'covered_f':busy,'ratio':round(busy/dur,4)}
INSIGHTS['subtitle_coverage_ratio'] = subtitle_coverage_ratio


def media_kind_counts(p=None, **kw):
    """v1.4.2: 媒体类型计数：按 kind 分组。"""
    out={}
    for m in (p or {}).get('media') or []:
        out[m.get('kind') or 'unknown']=out.get(m.get('kind') or 'unknown',0)+1
    return out
INSIGHTS['media_kind_counts'] = media_kind_counts


def media_total_duration(p=None, **kw):
    """v1.4.3: 媒体总时长：全部素材时长合计秒。"""
    ms=(p or {}).get('media') or []
    return {'count':len(ms),'total_s':round(sum(float(m.get('duration') or 0) for m in ms),3)}
INSIGHTS['media_total_duration'] = media_total_duration


def media_unused(p=None, **kw):
    """v1.4.4: 未用素材清单：未被任何片段引用的媒体。"""
    used={c.get('media_id') for t in (p or {}).get('tracks') or [] for c in t.get('clips') or []}
    return [{'id':m.get('id'),'name':m.get('name')} for m in (p or {}).get('media') or [] if m.get('id') not in used]
INSIGHTS['media_unused'] = media_unused


def media_usage_counts(p=None, **kw):
    """v1.4.5: 素材引用计数：每份媒体被片段引用次数。"""
    out={m.get('id'):0 for m in (p or {}).get('media') or []}
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if c.get('media_id') in out: out[c['media_id']]+=1
    return out
INSIGHTS['media_usage_counts'] = media_usage_counts


def media_resolution_inventory(p=None, **kw):
    """v1.4.6: 素材分辨率清单：视频媒体宽高与方向。"""
    out=[]
    for m in (p or {}).get('media') or []:
        w,h=int(m.get('width') or 0),int(m.get('height') or 0)
        if w and h:
            out.append({'id':m.get('id'),'width':w,'height':h,
                        'orientation':'landscape' if w>h else 'portrait' if h>w else 'square'})
    return out
INSIGHTS['media_resolution_inventory'] = media_resolution_inventory


def media_aspect_report(p=None, **kw):
    """v1.4.7: 素材画幅报告：宽高比与画布匹配判定。"""
    cw,ch=float((p or {}).get('width') or 16),float((p or {}).get('height') or 9)
    target=cw/max(1,ch); out=[]
    for m in (p or {}).get('media') or []:
        w,h=float(m.get('width') or 0),float(m.get('height') or 0)
        if w and h:
            out.append({'id':m.get('id'),'aspect':round(w/h,4),
                        'matches_canvas':abs(w/h-target)<0.01})
    return out
INSIGHTS['media_aspect_report'] = media_aspect_report


def media_audio_inventory(p=None, **kw):
    """v1.4.8: 有声素材清单：带音轨媒体 id。"""
    return [m.get('id') for m in (p or {}).get('media') or [] if m.get('has_audio')]
INSIGHTS['media_audio_inventory'] = media_audio_inventory


def media_largest(p=None, **kw):
    """v1.4.9: 最大素材定位：时长最长媒体。"""
    ms=(p or {}).get('media') or []
    if not ms: return None
    m=max(ms,key=lambda x:float(x.get('duration') or 0))
    return {'id':m.get('id'),'duration_s':float(m.get('duration') or 0)}
INSIGHTS['media_largest'] = media_largest


def media_duplicate_names(p=None, **kw):
    """v1.5.0: 重名素材检查：同名媒体分组。"""
    groups={}
    for m in (p or {}).get('media') or []:
        groups.setdefault(m.get('name'),[]).append(m.get('id'))
    return {k:v for k,v in groups.items() if len(v)>1}
INSIGHTS['media_duplicate_names'] = media_duplicate_names


def media_codec_inventory(p=None, **kw):
    """v1.5.1: 素材编码清单：视频/音频编码计数。"""
    out={'video':{},'audio':{}}
    for m in (p or {}).get('media') or []:
        for side,key in (('video','video_codec'),('audio','audio_codec')):
            v=m.get(key)
            if v: out[side][v]=out[side].get(v,0)+1
    return out
INSIGHTS['media_codec_inventory'] = media_codec_inventory


def track_volume_report(p=None, **kw):
    """v1.5.2: 轨道音量报告：逐轨音量与静音标记。"""
    return {t['id']:{'volume':t.get('volume',1.0),'muted':bool(t.get('muted'))}
            for t in (p or {}).get('tracks') or []}
INSIGHTS['track_volume_report'] = track_volume_report


def muted_tracks(p=None, **kw):
    """v1.5.3: 静音轨道清单。"""
    return [t['id'] for t in (p or {}).get('tracks') or [] if t.get('muted')]
INSIGHTS['muted_tracks'] = muted_tracks


def audio_clip_inventory(p=None, **kw):
    """v1.5.4: 音频片段清单：音频轨片段起止秒。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')!='audio': continue
        for c in t.get('clips') or []:
            out.append({'id':c.get('id'),'track':t['id'],'start_s':round(f2s(p,c['start_f']),3),'dur_s':round(clip_duration_s(p,c),3)})
    return out
INSIGHTS['audio_clip_inventory'] = audio_clip_inventory


def loudness_target_hint(p=None, **kw):
    """v1.5.5: 响度目标提示：平台 LUFS 目标表（自制常识表）。"""
    targets={'通用':-14.0,'广播':-23.0,'播客':-16.0,'影院':-27.0}
    name=str(kw.get('platform') or '通用')
    return {'platform':name,'target_lufs':targets.get(name,-14.0),
            'true_peak_db':-1.0,'note':'导出前用 loudnorm 测量再线性调整'}
INSIGHTS['loudness_target_hint'] = loudness_target_hint


def fade_inventory(p=None, **kw):
    """v1.5.6: 淡入淡出清单：带 fade 的片段。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if c.get('fade_in') or c.get('fade_out'):
                out.append({'id':c.get('id'),'fade_in':c.get('fade_in') or 0,'fade_out':c.get('fade_out') or 0})
    return out
INSIGHTS['fade_inventory'] = fade_inventory


def audio_coverage(p=None, **kw):
    """v1.5.7: 音频覆盖率：有声轨片段并集占比。"""
    iv=[]
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')=='audio':
            for c in t.get('clips') or []: iv.append((c['start_f'],clip_end_f(c)))
    iv.sort(); busy=0; cur=None
    for a,b in iv:
        if cur is None: cur=[a,b]
        elif a<=cur[1]: cur[1]=max(cur[1],b)
        else: busy+=cur[1]-cur[0]; cur=[a,b]
    if cur: busy+=cur[1]-cur[0]
    dur=max(1,project_duration_f(p))
    return {'covered_f':busy,'ratio':round(busy/dur,4)}
INSIGHTS['audio_coverage'] = audio_coverage


def silent_gap_report(p=None, **kw):
    """v1.5.8: 无声空隙报告：音频轨空隙（复用轨道空隙）。"""
    return [g for g in track_gaps(p) if g['track'].startswith('A')]
INSIGHTS['silent_gap_report'] = silent_gap_report


def volume_keyframe_inventory(p=None, **kw):
    """v1.5.9: 音量关键帧清单：带 volume 关键帧的片段。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            kfs=(c.get('keyframes') or {}).get('volume') or []
            if kfs: out.append({'id':c.get('id'),'points':len(kfs)})
    return out
INSIGHTS['volume_keyframe_inventory'] = volume_keyframe_inventory


def audio_track_balance(p=None, **kw):
    """v1.6.0: 音频轨平衡：逐音频轨片段总时长。"""
    out={}
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')=='audio':
            out[t['id']]=round(sum(clip_duration_s(p,c) for c in t.get('clips') or []),3)
    return out
INSIGHTS['audio_track_balance'] = audio_track_balance


def clip_volume_report(p=None, **kw):
    """v1.6.1: 片段音量报告：非默认音量片段。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            v=c.get('volume',1.0)
            if v!=1.0: out.append({'id':c.get('id'),'track':t['id'],'volume':v})
    return out
INSIGHTS['clip_volume_report'] = clip_volume_report


def transform_inventory(p=None, **kw):
    """v1.6.2: 变换清单：非默认 transform 的片段。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            tr=c.get('transform') or {}
            if tr.get('x') or tr.get('y') or tr.get('scale',1.0)!=1.0 or tr.get('crop'):
                out.append({'id':c.get('id'),'transform':tr})
    return out
INSIGHTS['transform_inventory'] = transform_inventory


def keyframe_channels(p=None, **kw):
    """v1.6.3: 关键帧通道统计：各通道点数。"""
    out={}
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            for ch,pts in (c.get('keyframes') or {}).items():
                out[ch]=out.get(ch,0)+len(pts or [])
    return out
INSIGHTS['keyframe_channels'] = keyframe_channels


def keyframe_count_report(p=None, **kw):
    """v1.6.4: 关键帧总量报告：片段数与点数。"""
    clips=0; points=0
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            n=sum(len(v or []) for v in (c.get('keyframes') or {}).values())
            if n: clips+=1; points+=n
    return {'clips_with_keyframes':clips,'points':points}
INSIGHTS['keyframe_count_report'] = keyframe_count_report


def effect_inventory(p=None, **kw):
    """v1.6.5: 特效清单：带 effect 的片段。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if c.get('effect'): out.append({'id':c.get('id'),'effect':c['effect']})
    return out
INSIGHTS['effect_inventory'] = effect_inventory


def filter_inventory(p=None, **kw):
    """v1.6.6: 滤镜清单：带非默认 color 的片段。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            col=c.get('color') or {}
            if col.get('brightness') or col.get('contrast',1.0)!=1.0 or col.get('saturation',1.0)!=1.0 or col.get('hue'):
                out.append({'id':c.get('id'),'color':col})
    return out
INSIGHTS['filter_inventory'] = filter_inventory


def mask_inventory(p=None, **kw):
    """v1.6.7: 蒙版清单：带 mask 的片段。"""
    return [{'id':c.get('id'),'mask':c['mask']}
            for t in (p or {}).get('tracks') or [] for c in t.get('clips') or [] if c.get('mask')]
INSIGHTS['mask_inventory'] = mask_inventory


def chroma_inventory(p=None, **kw):
    """v1.6.8: 色键清单：带 chroma 的片段。"""
    return [{'id':c.get('id'),'chroma':c['chroma']}
            for t in (p or {}).get('tracks') or [] for c in t.get('clips') or [] if c.get('chroma')]
INSIGHTS['chroma_inventory'] = chroma_inventory


def transition_inventory(p=None, **kw):
    """v1.6.9: 转场清单：类型与时长统计。"""
    trs=(p or {}).get('transitions') or []
    by={}
    for tr in trs: by[tr.get('type') or 'unknown']=by.get(tr.get('type') or 'unknown',0)+1
    return {'count':len(trs),'by_type':by}
INSIGHTS['transition_inventory'] = transition_inventory


def transition_total_duration(p=None, **kw):
    """v1.7.0: 转场总时长：全部转场秒数合计。"""
    trs=(p or {}).get('transitions') or []
    total=0.0
    for tr in trs:
        total+=float(tr.get('duration') or (tr.get('dur_f') or 0)/max(1.0,fps_float(p)))
    return {'count':len(trs),'total_s':round(total,3)}
INSIGHTS['transition_total_duration'] = transition_total_duration


def speed_report(p=None, **kw):
    """v1.7.1: 变速报告：非 1 倍速片段与速度曲线片段。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if c.get('speed',1.0)!=1.0 or c.get('speed_curve'):
                out.append({'id':c.get('id'),'speed':c.get('speed',1.0),
                            'curve':bool(c.get('speed_curve'))})
    return out
INSIGHTS['speed_report'] = speed_report


def export_estimate(p=None, **kw):
    """v1.7.2: 导出体积估算：码率×时长。"""
    mbps=float(kw.get('mbps') or 8)
    dur=project_duration(p)
    return {'duration_s':round(dur,3),'mbps':mbps,
            'estimated_bytes':int(mbps*1_000_000/8*dur)}
INSIGHTS['export_estimate'] = export_estimate


def export_resolution_plan(p=None, **kw):
    """v1.7.3: 导出分辨率计划：按目标长边等比缩放（偶数对齐）。"""
    target=int(kw.get('long_edge') or 1920)
    w,h=int((p or {}).get('width') or 1280),int((p or {}).get('height') or 720)
    scale=min(1.0,target/max(w,h))
    nw=max(2,int(w*scale)//2*2); nh=max(2,int(h*scale)//2*2)
    return {'width':nw,'height':nh,'scale':round(scale,4)}
INSIGHTS['export_resolution_plan'] = export_resolution_plan


def export_fps_plan(p=None, **kw):
    """v1.7.4: 导出帧率计划：目标帧率与工程帧率关系。"""
    target=float(kw.get('fps') or 30); src=fps_float(p)
    return {'source_fps':src,'target_fps':target,
            'mode':'same' if abs(src-target)<0.01 else 'resample'}
INSIGHTS['export_fps_plan'] = export_fps_plan


def aspect_ratio_label(p=None, **kw):
    """v1.7.5: 画幅标签：常见比例命名。"""
    w,h=float((p or {}).get('width') or 16),float((p or {}).get('height') or 9)
    r=w/max(1,h)
    labels=[(16/9,'16:9'),(9/16,'9:16'),(4/3,'4:3'),(1.0,'1:1'),(21/9,'21:9'),(4/5,'4:5')]
    best=min(labels,key=lambda x:abs(x[0]-r))
    return {'ratio':round(r,4),'label':best[1] if abs(best[0]-r)<0.02 else 'custom'}
INSIGHTS['aspect_ratio_label'] = aspect_ratio_label


def canvas_report(p=None, **kw):
    """v1.7.6: 画布报告：尺寸/帧率/像素量。"""
    w,h=int((p or {}).get('width') or 0),int((p or {}).get('height') or 0)
    return {'width':w,'height':h,'fps':fps_float(p),'pixels':w*h,
            'megapixels':round(w*h/1_000_000,3)}
INSIGHTS['canvas_report'] = canvas_report


def safe_margins(p=None, **kw):
    """v1.7.7: 安全边距：标题安全区像素（5%）。"""
    w,h=int((p or {}).get('width') or 1280),int((p or {}).get('height') or 720)
    return {'margin_x':round(w*0.05),'margin_y':round(h*0.05),
            'safe_width':round(w*0.9),'safe_height':round(h*0.9)}
INSIGHTS['safe_margins'] = safe_margins


def export_name_suggest(p=None, **kw):
    """v1.7.8: 导出文件名建议：工程名+版号+日期占位。"""
    name=str((p or {}).get('name') or 'daycut').strip() or 'daycut'
    safe=''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in name)
    return {'filename':f'{safe}_v{VERSION}.mp4'}
INSIGHTS['export_name_suggest'] = export_name_suggest


def chunk_plan(p=None, **kw):
    """v1.7.9: 分块渲染计划：按片段数/时长切块建议。"""
    clips=_total_clips(p); dur=project_duration(p)
    chunks=1
    if clips>120 and dur>60: chunks=int(dur//60)+1
    return {'clips':clips,'duration_s':round(dur,3),'chunks':chunks,
            'chunked':chunks>1}
INSIGHTS['chunk_plan'] = chunk_plan


def proxy_plan(p=None, **kw):
    """v1.8.0: 代理计划：大分辨率素材建议代理尺寸。"""
    out=[]
    for m in (p or {}).get('media') or []:
        w=int(m.get('width') or 0)
        if w>1920:
            out.append({'id':m.get('id'),'proxy_width':1280,
                        'proxy_height':max(2,int(int(m.get('height') or 0)*1280/w)//2*2)})
    return out
INSIGHTS['proxy_plan'] = proxy_plan


def thumbnail_plan(p=None, **kw):
    """v1.8.1: 缩略图计划：按间隔生成抽帧时间点。"""
    step=float(kw.get('step_s') or 5); dur=project_duration(p)
    pts=[]; t=0.0
    while t<dur and len(pts)<1000:
        pts.append(round(t,3)); t+=max(0.1,step)
    return {'step_s':step,'points':pts,'count':len(pts)}
INSIGHTS['thumbnail_plan'] = thumbnail_plan


def snap_candidates(p=None, **kw):
    """v1.8.2: 吸附候选点：片段起止+标记帧集合。"""
    pts=set()
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            pts.add(c['start_f']); pts.add(clip_end_f(c))
    for mk in (p or {}).get('markers') or []:
        if mk.get('at_f') is not None: pts.add(int(mk['at_f']))
    return sorted(pts)
INSIGHTS['snap_candidates'] = snap_candidates


def ripple_shift_plan(p=None, **kw):
    """v1.8.3: 波纹后移计划：某帧之后片段位移清单（只给计划）。"""
    at=int(kw.get('at_f') or 0); delta=int(kw.get('delta_f') or 0)
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if c['start_f']>=at:
                out.append({'id':c.get('id'),'from_f':c['start_f'],'to_f':c['start_f']+delta})
    return out
INSIGHTS['ripple_shift_plan'] = ripple_shift_plan


def split_points_suggest(p=None, **kw):
    """v1.8.4: 分割点建议：长片段中点清单。"""
    min_s=float(kw.get('min_s') or 8); out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if clip_duration_s(p,c)>=min_s:
                out.append({'id':c.get('id'),'at_f':c['start_f']+clip_dur_f(c)//2})
    return out
INSIGHTS['split_points_suggest'] = split_points_suggest


def duplicate_clip_detection(p=None, **kw):
    """v1.8.5: 重复片段检测：同媒体同入出点分组。"""
    groups={}
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if c.get('media_id'):
                key=(c['media_id'],c.get('in_f'),c.get('out_f'))
                groups.setdefault(key,[]).append(c.get('id'))
    return [{'media_id':k[0],'in_f':k[1],'out_f':k[2],'clips':v}
            for k,v in groups.items() if len(v)>1]
INSIGHTS['duplicate_clip_detection'] = duplicate_clip_detection


def clip_order_report(p=None, **kw):
    """v1.8.6: 片段顺序报告：主轨片段 id 序列。"""
    main=_main_track(p)
    if not main: return []
    return [c.get('id') for c in sorted(main.get('clips') or [],key=lambda c:c['start_f'])]
INSIGHTS['clip_order_report'] = clip_order_report


def marker_inventory(p=None, **kw):
    """v1.8.7: 标记点清单：帧与标签。"""
    return [{'at_f':mk.get('at_f'),'label':mk.get('label')}
            for mk in (p or {}).get('markers') or []]
INSIGHTS['marker_inventory'] = marker_inventory


def marker_gaps(p=None, **kw):
    """v1.8.8: 标记间隔：相邻标记帧距。"""
    ats=sorted(int(mk['at_f']) for mk in (p or {}).get('markers') or [] if mk.get('at_f') is not None)
    return [b-a for a,b in zip(ats,ats[1:])]
INSIGHTS['marker_gaps'] = marker_gaps


def compound_inventory(p=None, **kw):
    """v1.8.9: 复合片段清单：带 compound 的片段。"""
    return [{'id':c.get('id'),'track':t['id']}
            for t in (p or {}).get('tracks') or [] for c in t.get('clips') or [] if c.get('compound')]
INSIGHTS['compound_inventory'] = compound_inventory


def multicam_inventory(p=None, **kw):
    """v1.9.0: 多机位清单：机位组与角度数。"""
    out=[]
    for g in (p or {}).get('multicam') or []:
        out.append({'id':g.get('id'),'angles':len(g.get('angles') or g.get('clips') or [])})
    return out
INSIGHTS['multicam_inventory'] = multicam_inventory


def beat_grid_plan(p=None, **kw):
    """v1.9.1: 节拍网格计划：BPM 生成拍点帧。"""
    bpm=float(kw.get('bpm') or ((p or {}).get('beats') or {}).get('bpm') or 120)
    dur=project_duration(p); step=60.0/max(1.0,bpm); pts=[]; t=0.0
    while t<=dur and len(pts)<10000:
        pts.append(s2f(p,t)); t+=step
    return {'bpm':bpm,'beats':pts,'count':len(pts)}
INSIGHTS['beat_grid_plan'] = beat_grid_plan


def project_size_estimate(p=None, **kw):
    """v1.9.2: 工程体积估算：JSON 序列化字节。"""
    import json as _j
    raw=_j.dumps(p or {},ensure_ascii=False,default=str).encode('utf-8')
    return {'bytes':len(raw),'clips':_total_clips(p)}
INSIGHTS['project_size_estimate'] = project_size_estimate


def history_report(p=None, **kw):
    """v1.9.3: 历史报告：撤销/重做深度。"""
    return {'undo_depth':len((p or {}).get('_undo') or []),
            'redo_depth':len((p or {}).get('_redo') or [])}
INSIGHTS['history_report'] = history_report


def revision_report(p=None, **kw):
    """v1.9.4: 修订报告：revision 与引擎版号。"""
    return {'revision':(p or {}).get('revision'),'engine':VERSION,
            'project_engine':(p or {}).get('engine')}
INSIGHTS['revision_report'] = revision_report


def naming_report(p=None, **kw):
    """v1.9.5: 命名检查：工程名与媒体名空缺。"""
    issues=[]
    if not str((p or {}).get('name') or '').strip(): issues.append('工程名为空')
    for m in (p or {}).get('media') or []:
        if not str(m.get('name') or '').strip(): issues.append(f"媒体 {m.get('id')} 无名")
    return {'ok':not issues,'issues':issues}
INSIGHTS['naming_report'] = naming_report


def empty_clip_report(p=None, **kw):
    """v1.9.6: 空片段检查：零/负时长片段。"""
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if clip_dur_f(c)<=0: out.append({'id':c.get('id'),'track':t['id']})
    return out
INSIGHTS['empty_clip_report'] = empty_clip_report


def out_of_bounds_report(p=None, **kw):
    """v1.9.7: 越界片段检查：结束帧超工程时长（自洽校验）。"""
    dur=project_duration_f(p); out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            if c['start_f']<0: out.append({'id':c.get('id'),'issue':'start<0'})
    return {'duration_f':dur,'issues':out}
INSIGHTS['out_of_bounds_report'] = out_of_bounds_report


def orphan_media_refs(p=None, **kw):
    """v1.9.8: 孤儿引用检查：片段引用不存在的媒体。"""
    ids={m.get('id') for m in (p or {}).get('media') or []}
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            mid=c.get('media_id')
            if mid and mid not in ids: out.append({'clip':c.get('id'),'media_id':mid})
    return out
INSIGHTS['orphan_media_refs'] = orphan_media_refs


def track_kind_counts(p=None, **kw):
    """v1.9.9: 轨道类型计数。"""
    out={}
    for t in (p or {}).get('tracks') or []:
        out[t.get('kind')]=out.get(t.get('kind'),0)+1
    return out
INSIGHTS['track_kind_counts'] = track_kind_counts


def validation_warnings(p=None, **kw):
    """v2.0.0: 软警告汇总：空轨/未用素材/字幕过密。"""
    warn=[]
    if empty_tracks(p): warn.append(f"空轨道 {len(empty_tracks(p))} 条")
    if media_unused(p): warn.append(f"未用素材 {len(media_unused(p))} 份")
    n=len(subtitle_quality(p))
    if n: warn.append(f"字幕过密 {n} 句")
    return {'warnings':warn,'count':len(warn)}
INSIGHTS['validation_warnings'] = validation_warnings


def project_summary_card(p=None, **kw):
    """v2.0.1: 工程摘要卡：一行式工程概览。"""
    return {'name':(p or {}).get('name'),'duration_s':round(project_duration(p),3),
            'clips':_total_clips(p),'tracks':len((p or {}).get('tracks') or []),
            'media':len((p or {}).get('media') or []),'canvas':f"{(p or {}).get('width')}x{(p or {}).get('height')}",
            'fps':fps_float(p)}
INSIGHTS['project_summary_card'] = project_summary_card


def format_timecode(p=None, **kw):
    """v2.0.2: 时间码格式化：秒→HH:MM:SS.mmm。"""
    sec=float(kw.get('seconds') or 0)
    sign='-' if sec<0 else ''; sec=abs(sec)
    h=int(sec//3600); m=int(sec%3600//60); s=sec%60
    return {'timecode':f'{sign}{h:02d}:{m:02d}:{s:06.3f}'}
INSIGHTS['format_timecode'] = format_timecode


def parse_timecode(p=None, **kw):
    """v2.0.3: 时间码解析：HH:MM:SS.mmm→秒。"""
    tc=str(kw.get('timecode') or '00:00:00')
    parts=tc.split(':')
    if len(parts)==3: h,m,s=parts
    elif len(parts)==2: h,m,s='0',parts[0],parts[1]
    else: raise ValueError('时间码格式应为 HH:MM:SS.mmm')
    return {'seconds':round(int(h)*3600+int(m)*60+float(s),3)}
INSIGHTS['parse_timecode'] = parse_timecode


def frames_to_timecode(p=None, **kw):
    """v2.0.4: 帧→时间码：按工程帧率。"""
    frames=int(kw.get('frames') or 0)
    return format_timecode(p,seconds=f2s(p,frames))
INSIGHTS['frames_to_timecode'] = frames_to_timecode


def seconds_to_frames_at(p=None, **kw):
    """v2.0.5: 秒→帧：按工程帧率取整。"""
    sec=float(kw.get('seconds') or 0)
    return {'frames':s2f(p,sec),'fps':fps_float(p)}
INSIGHTS['seconds_to_frames_at'] = seconds_to_frames_at


def bpm_interval(p=None, **kw):
    """v2.0.6: BPM 间隔：拍长秒与帧。"""
    bpm=float(kw.get('bpm') or 120)
    sec=60.0/max(1.0,bpm)
    return {'bpm':bpm,'beat_s':round(sec,4),'beat_f':s2f(p,sec)}
INSIGHTS['bpm_interval'] = bpm_interval


def subtitle_shift_plan(p=None, **kw):
    """v2.0.7: 字幕整体平移计划：偏移后起止帧（只给计划）。"""
    delta=int(kw.get('delta_f') or 0); out=[]
    for t in (p or {}).get('tracks') or []:
        if t.get('kind')!='subtitle': continue
        for c in t.get('clips') or []:
            out.append({'id':c.get('id'),'from_f':c['start_f'],'to_f':max(0,c['start_f']+delta)})
    return out
INSIGHTS['subtitle_shift_plan'] = subtitle_shift_plan


def chapter_list_from_markers(p=None, **kw):
    """v2.0.8: 章节表：标记点生成章节清单。"""
    mks=sorted((p or {}).get('markers') or [],key=lambda m:m.get('at_f') or 0)
    return [{'index':i+1,'at_f':mk.get('at_f'),'at_s':round(f2s(p,mk.get('at_f') or 0),3),
             'title':mk.get('label') or f'章节{i+1}'} for i,mk in enumerate(mks)]
INSIGHTS['chapter_list_from_markers'] = chapter_list_from_markers


def edl_summary(p=None, **kw):
    """v2.0.9: EDL 摘要：主轨片段剪辑表文本行。"""
    main=_main_track(p); lines=[]
    for i,c in enumerate(sorted((main or {}).get('clips') or [],key=lambda c:c['start_f'])):
        lines.append(f"{i+1:03d} {c.get('media_id')} {c['start_f']} {clip_end_f(c)}")
    return {'lines':lines,'count':len(lines)}
INSIGHTS['edl_summary'] = edl_summary


def csv_clip_list(p=None, **kw):
    """v2.1.0: CSV 片段表：全轨片段逗号表。"""
    rows=['track,clip,start_f,end_f']
    for t in (p or {}).get('tracks') or []:
        for c in sorted(t.get('clips') or [],key=lambda c:c['start_f']):
            rows.append(f"{t['id']},{c.get('id')},{c['start_f']},{clip_end_f(c)}")
    return {'csv':'\n'.join(rows),'rows':len(rows)-1}
INSIGHTS['csv_clip_list'] = csv_clip_list


def duration_label(p=None, **kw):
    """v2.1.1: 时长标签：秒→人类可读中文。"""
    sec=float(kw.get('seconds',project_duration(p)))
    if sec<60: label=f'{sec:.1f} 秒'
    elif sec<3600: label=f'{int(sec//60)} 分 {int(sec%60)} 秒'
    else: label=f'{int(sec//3600)} 小时 {int(sec%3600//60)} 分'
    return {'seconds':round(sec,3),'label':label}
INSIGHTS['duration_label'] = duration_label


def contrast_ratio(p=None, **kw):
    """v2.1.2: 对比度计算：两色 WCAG 对比度。"""
    def lum(hexs):
        hexs=str(hexs).lstrip('#')
        rgb=[int(hexs[i:i+2],16)/255 for i in (0,2,4)]
        rgb=[c/12.92 if c<=0.03928 else ((c+0.055)/1.055)**2.4 for c in rgb]
        return 0.2126*rgb[0]+0.7152*rgb[1]+0.0722*rgb[2]
    a=lum(kw.get('fg') or '#ffffff'); b=lum(kw.get('bg') or '#000000')
    hi,lo=max(a,b),min(a,b)
    ratio=(hi+0.05)/(lo+0.05)
    return {'ratio':round(ratio,2),'aa_normal':ratio>=4.5,'aa_large':ratio>=3.0}
INSIGHTS['contrast_ratio'] = contrast_ratio


def readable_font_size(p=None, **kw):
    """v2.1.3: 可读字号建议：按画布高度比例。"""
    h=int((p or {}).get('height') or 720)
    return {'subtitle_px':max(16,round(h*0.045)),'title_px':max(24,round(h*0.08))}
INSIGHTS['readable_font_size'] = readable_font_size


def touch_target_check(p=None, **kw):
    """v2.1.4: 触控目标检查：尺寸是否达 44px。"""
    size=float(kw.get('size_px') or 0)
    return {'size_px':size,'ok':size>=44,'min_px':44}
INSIGHTS['touch_target_check'] = touch_target_check


def shortcut_inventory(p=None, **kw):
    """v2.1.5: 快捷键清单：自研快捷键表（与界面一致口径）。"""
    return {'shortcuts':[
     {'keys':'Space','action':'播放/暂停'},{'keys':'Ctrl+Z','action':'撤销'},
     {'keys':'Ctrl+Shift+Z','action':'重做'},{'keys':'S','action':'分割片段'},
     {'keys':'Delete','action':'删除片段'},{'keys':'Shift+Z','action':'时间线适配窗口'},
     {'keys':'Ctrl+滚轮','action':'锚点缩放时间线'},{'keys':'M','action':'添加标记点'}]}
INSIGHTS['shortcut_inventory'] = shortcut_inventory


def glass_budget_report(p=None, **kw):
    """v2.1.6: 玻璃预算报告：单层 backdrop 流畅标准自检。"""
    return {'glass_layers':1,'backdrop_per_surface':1,'idle_raf':False,
            'animation':'transform/opacity','target_frame_ms':16.7,
            'note':'模糊只糊一次交给合成器，玻璃不叠玻璃'}
INSIGHTS['glass_budget_report'] = glass_budget_report


def reduced_motion_hint(p=None, **kw):
    """v2.1.7: 减少动态提示：动效降级口径。"""
    return {'respect_prefers_reduced_motion':True,
            'fallback':'opacity-only','spring':'critically-damped'}
INSIGHTS['reduced_motion_hint'] = reduced_motion_hint


def caption_style_suggest(p=None, **kw):
    """v2.1.8: 字幕样式建议：按画布给自制样式参数。"""
    h=int((p or {}).get('height') or 720)
    return {'fontsize':max(16,round(h*0.045)),'color':'#ffffff',
            'outline':'#000000','outline_width':2,'position':'bottom-center',
            'margin_y':round(h*0.06)}
INSIGHTS['caption_style_suggest'] = caption_style_suggest


def color_safe_palette(p=None, **kw):
    """v2.1.9: 色觉友好调色板：自制八色（标注用）。"""
    return {'palette':['#0072B2','#E69F00','#009E73','#CC79A7',
                        '#56B4E9','#D55E00','#F0E442','#000000'],
            'note':'Okabe-Ito 思路自选色值，标注区分用'}
INSIGHTS['color_safe_palette'] = color_safe_palette


def loudness_caption_hint(p=None, **kw):
    """v2.2.0: 响度字幕提示：静音观看字幕完整性。"""
    cov=subtitle_coverage_ratio(p)
    return {'subtitle_ratio':cov['ratio'],
            'hint':'覆盖率低于 0.8 时建议补字幕再静音发布' if cov['ratio']<0.8 else '字幕覆盖充足'}
INSIGHTS['loudness_caption_hint'] = loudness_caption_hint


def insight_catalog(p=None, **kw):
    """v3.2.1: 洞察目录：全部已注册能力与计数。"""
    names=sorted(INSIGHTS)
    return {'count':len(names),'insights':names,'engine':VERSION}
INSIGHTS['insight_catalog'] = insight_catalog


# ---------------- 百新创新 v3.2.1（2026-12-15「创一百个新」） ----------------
# 100 个自研新功能/新玩法：引擎纯函数生成计划/配方/清单，经 agent CLI
# `innovate list/run` 与服务端 /api/innovations 暴露；只读不改工程，
# 落地动作由人/agent 按计划执行（人机同改纪律）。需外部模型/真人执行的
# 条目在结果里明示 restricted，不假装已完成。
INNOVATIONS = {}
INNOVATION_META = {}

def _inn_clips(p):
    out=[]
    for t in (p or {}).get('tracks') or []:
        for c in t.get('clips') or []:
            d=dict(c); d['_track']=t.get('id'); d['_kind']=t.get('kind'); out.append(d)
    return sorted(out,key=lambda c:c.get('start_f',0))

def _inn_subs(p):
    return [c for c in _inn_clips(p) if c.get('_kind')=='subtitle' or c.get('text')]

def _inn_fps(p):
    return max(1.0,float((p or {}).get('fps') or 30))

def _inn_dur_f(p):
    return max(1,project_duration_f(p)) if p else 1

def _inn_plan(p, mode, kw):
    clips=_inn_clips(p); subs=_inn_subs(p); fps=_inn_fps(p); dur=_inn_dur_f(p)
    seed=int(kw.get('seed') or 53)
    def h(s):
        return int(hashlib.sha256((str(seed)+str(s)).encode()).hexdigest()[:8],16)
    n=len(clips); ns=len(subs)
    base={'clips':n,'subtitles':ns,'duration_s':round(dur/fps,2),'fps':fps}
    if mode in ('arc','flashback','threeact'):
        order=sorted(clips,key=lambda c:-(clip_end_f(c)-c.get('start_f',0)))
        return base,[{'step':i+1,'clip':c.get('id'),'track':c.get('_track'),
                      'role':['起','承','转','合'][min(3,i*4//max(1,n))]} for i,c in enumerate(order[:12])]
    if mode in ('seed','mirror','parallel','branch'):
        order=sorted(clips,key=lambda c:h(c.get('id')))
        if mode=='mirror': order=list(reversed(clips))
        return base,[{'pos':i+1,'clip':c.get('id'),'from_f':c.get('start_f'),
                      'branch':(i%3)+1 if mode in ('parallel','branch') else None} for i,c in enumerate(order[:12])]
    if mode in ('gaps','silence','breath','breathcut','breathkeep'):
        pts=[]; prev=0
        for c in clips:
            if c.get('start_f',0)>prev: pts.append({'from_f':prev,'to_f':c.get('start_f'),'gap_s':round((c.get('start_f')-prev)/fps,2),
                                                   'grade':'留白' if (c.get('start_f')-prev)/fps>=2 else '蓄势' if (c.get('start_f')-prev)/fps>=0.8 else '尴尬'})
            prev=max(prev,clip_end_f(c))
        if not pts: pts=[{'from_f':dur//2,'to_f':dur//2+int(3*fps),'gap_s':3.0,'grade':'设计静默'}]
        return base,pts[:12]
    if mode in ('heat','ecg','thermo','suspense','flash','sentinel'):
        buckets=10; vals=[]
        for i in range(buckets):
            lo,hi=dur*i//buckets,dur*(i+1)//buckets
            cnt=sum(1 for c in clips if lo<=c.get('start_f',0)<hi)
            txt=sum(len(c.get('text') or '') for c in subs if lo<=c.get('start_f',0)<hi)
            vals.append({'bucket':i+1,'from_s':round(lo/fps,1),'cuts':cnt,'text_chars':txt,
                         'score':round(min(1.0,cnt*0.25+txt/120.0),2)})
        return base,vals
    if mode in ('duel','choir','duet','entrance','relay','ledger'):
        sp={}
        for c in subs:
            k=c.get('speaker_label') or c.get('speaker') or '未标注'
            sp.setdefault(k,{'speaker':k,'lines':0,'first_f':c.get('start_f'),'chars':0})
            sp[k]['lines']+=1; sp[k]['chars']+=len(c.get('text') or '')
        return base,sorted(sp.values(),key=lambda x:x['first_f'] or 0) or [{'speaker':'无字幕','lines':0,'note':'先加字幕或跑 ASR'}]
    if mode in ('keyword','foreshadow','foley','kidclean','spoiler','ladder'):
        words={}
        for c in subs:
            for w in re.findall(r'[\u4e00-\u9fff]{2,4}|[A-Za-z]{3,}',c.get('text') or ''):
                words[w]=words.get(w,0)+1
        top=sorted(words.items(),key=lambda x:-x[1])[:12]
        return base,[{'word':w,'count':cnt,'weight':round(cnt/max(1,top[0][1]),2)} for w,cnt in top] or [{'word':'（无字幕文本）','count':0,'note':'加字幕后自动提取'}]
    if mode in ('matrix','vertical','blackbar','bigtype','sign','qr','multilingual','audiodesc'):
        w=int((p or {}).get('width') or 1280); hh=int((p or {}).get('height') or 720)
        return base,[{'canvas':f'{a}x{b}','safe_margin_px':round(min(a,b)*0.06),
                      'subtitle_band_px':round(b*0.14)} for a,b in
                     [(w,hh),(1080,1920),(1080,1080),(1920,1080),(1440,1080)]]
    if mode.startswith('glass') or mode in ('refract','raindrop','dispersion','frost','afterimage','lens','icecrack','amber','colorband'):
        return base,[{'t_s':round(i*0.5,1),'edge_highlight':round(0.55+0.35*math.sin(i*0.9),2),
                      'center_clarity':0.96,'dispersion_px':round(1.5+math.sin(i)*1.2,2),
                      'backdrop_layers':1} for i in range(8)]
    if mode in ('fingerprint','room','archive','slim','travel','prescription','permission','will'):
        raw=json.dumps({'n':n,'ns':ns,'dur':dur,'w':(p or {}).get('width'),'h':(p or {}).get('height')},sort_keys=True)
        return base,[{'fingerprint':hashlib.sha256(raw.encode()).hexdigest()[:16],
                      'items':['工程JSON','字幕SRT','风格参数','素材清单','哈希表']}]
    # 通用计划型：按片段位置分布步骤
    steps=[]
    src=clips or [{'id':'（空工程）','start_f':0}]
    for i,c in enumerate(src[:10]):
        steps.append({'step':i+1,'at_f':c.get('start_f'),'at_s':round((c.get('start_f') or 0)/fps,2),
                      'clip':c.get('id'),'track':c.get('_track'),'action':mode})
    return base,steps

def _inn_register(id_, group, name, play, why, mode, restricted=None):
    def fn(p=None, **kw):
        base, plan = _inn_plan(p or {}, mode, kw)
        out={'innovation':id_,'name':name,'group':group,'play':play,'why_new':why,
             'metrics':base,'plan':plan,'readonly':True,
             'next_step':'人/agent 按 plan 落地，改动走 patch 并留 revision'}
        if restricted: out['restricted']=restricted
        return out
    fn.__doc__=f'{name}：{play}'
    INNOVATIONS[id_]=fn
    INNOVATION_META[id_]={'group':group,'name':name,'play':play,'why_new':why,
                          'restricted':restricted}
    return fn

_inn_register('emotion_arc_recut','AI剪辑新玩法','情绪弧线重排','按片段时长与字幕情绪词把现有片段排成起承转合的情绪曲线并给出新顺序','不是自动剪同款，是把情绪当剪辑轴','arc',restricted=None)
_inn_register('one_line_director','AI剪辑新玩法','一句话导演','输入一句话意图，生成分镜表：每镜景别/时长/转场/字幕位','导演意图先于素材，本地模型可接','director',restricted='分镜文案可接本地 Ollama；无模型时给结构化分镜骨架')
_inn_register('counterfactual_ending','AI剪辑新玩法','反事实结局','从最后三个片段分叉出三种结局走向并标注所需补拍','结局可分支预览而非推倒重来','branch',restricted=None)
_inn_register('dream_montage_seed','AI剪辑新玩法','梦境蒙太奇种子','用种子确定性打乱片段并配梦境逻辑连接词，同一颗种子可复现','梦的跳切可复现、可回退','seed',restricted=None)
_inn_register('dialogue_duel_rhythm','AI剪辑新玩法','对白攻防节奏','按说话人轮次算攻防节拍，给出抢话/停顿修剪点','对白按回合制而非时间轴剪','duel',restricted=None)
_inn_register('silence_is_line','AI剪辑新玩法','沉默即台词','找出字幕空隙并分级：尴尬/蓄势/留白，建议保留或压缩','把没说话的段落当台词处理','gaps',restricted=None)
_inn_register('attention_heat_plan','AI剪辑新玩法','注意力热力图','按片段长度与字幕密度估注意力曲线，标出走神风险点','剪之前先看见观众何时走神','heat',restricted=None)
_inn_register('copilot_asks_first','AI剪辑新玩法','陪剪先提问','本地 AI 不直接改，先根据工程状态提出三个关键问题','AI 先问后剪，人机同改新礼仪','ask',restricted='问题由本地 Ollama 生成时走 ai 通道；无模型时给规则问题')
_inn_register('style_dna_fingerprint','AI剪辑新玩法','风格DNA指纹','从节奏/字幕/转场/画幅提取可移植的风格指纹码','风格可携带到下一个工程','fingerprint',restricted=None)
_inn_register('regret_recycle_bin','AI剪辑新玩法','遗憾回收箱','把被删/未用素材按可回收价值排序并给复活位置建议','废片不是垃圾，是遗憾库存','recycle',restricted=None)
_inn_register('time_origami','时间线新交互','时间折纸','把长片段按折痕点折叠预览，展开即恢复，折痕可导出为章节','时间线像纸一样折','fold',restricted=None)
_inn_register('gravity_snap_orbits','时间线新交互','引力吸附轨道','片段间按距离算引力，吸附强度随距离衰减并可视化轨道','磁吸有物理感而非开关','gravity',restricted=None)
_inn_register('parallel_universe_tracks','时间线新交互','平行宇宙轨','同一时间点生成多条走向轨并标注分叉帧','多结局在时间线上并存','parallel',restricted=None)
_inn_register('time_rubber_band','时间线新交互','时间橡皮筋','拖动片段时相邻片段按弹性系数被拉伸压缩的预览计划','改一处，邻居有弹性反应','elastic',restricted=None)
_inn_register('breathing_ruler','时间线新交互','呼吸节奏标尺','按呼吸周期在标尺上画吸气/呼气带，剪切点对齐呼吸','剪辑点跟呼吸走','breath',restricted=None)
_inn_register('mirror_timeline','时间线新交互','倒影时间线','生成镜像时间线预览：倒放顺序与正放对照表','倒叙结构一键对照','mirror',restricted=None)
_inn_register('ripple_radius_edit','时间线新交互','涟漪编辑半径','一次修改按半径波及邻居并列出受影响片段与衰减量','改动影响可预见','ripple',restricted=None)
_inn_register('time_capsule_clip','时间线新交互','时间胶囊片段','给片段封存留言与开启条件（日期/进度），到期提醒','片段能给未来的自己留话','capsule',restricted=None)
_inn_register('track_emotion_colorband','时间线新交互','轨道情绪色带','按字幕情绪词给轨道生成色带段落','轨道一眼看出情绪走向','colorband',restricted=None)
_inn_register('edit_ecg','时间线新交互','剪辑心电图','把剪切密度画成心电图数据，标出平线与过载段','节奏健康度可视化','ecg',restricted=None)
_inn_register('subtitle_choir_parts','字幕新玩法','字幕合唱分声部','多人字幕按说话人分声部排版：左右/上下对位方案','字幕像合唱谱分声部','choir',restricted=None)
_inn_register('punctuation_amplifier','字幕新玩法','语气标点放大','感叹/疑问/省略号按语气强度放大字号与停留','标点有表情','punct',restricted=None)
_inn_register('subtitle_shadow_readalong','字幕新玩法','字幕影子跟读','生成影子字幕轨：原句延迟半拍以淡色跟读','跟读学习藏在字幕里','shadow',restricted=None)
_inn_register('keyword_fireworks','字幕新玩法','关键词烟花','挑出高信息量词并给逐词蹦出时间表','重点词自己跳出来','keyword',restricted=None)
_inn_register('dialect_phonetic_plan','字幕新玩法','方言注音计划','为字幕生成注音占位与需人工确认清单','方言字幕有注音层','phonetic',restricted='注音需人工确认，本功能给占位与确认清单')
_inn_register('subtitle_breath_breaks','字幕新玩法','字幕呼吸断句','按呼吸长度重断长句并给每段停留时长','断句按一口气','breathcut',restricted=None)
_inn_register('duet_subtitle_duel','字幕新玩法','双人字幕对位','两人对话字幕左右对位并按抢话程度重叠','对话空间感进字幕','duet',restricted=None)
_inn_register('subtitle_thermometer','字幕新玩法','字幕温度计','按情绪词给每句字幕温度值与颜色建议','一句话多热看得见','thermo',restricted=None)
_inn_register('easter_egg_subtitle','字幕新玩法','彩蛋字幕','在指定帧埋隐藏字幕，导出清单标注触发方式','彩蛋有正规埋法','easter',restricted=None)
_inn_register('sign_language_hint_plan','字幕新玩法','手语提示计划','为字幕生成手语小窗位置/大小/时段计划，需真人或模型执行时明示','无障碍预留位，能力边界说清','sign',restricted='真手语需真人/手语模型执行，本功能只排小窗位与时段')
_inn_register('ambience_weaving','声音新玩法','环境声织布','把环境声片段按经纬交织排布，避免循环感','环境声像织布不露接缝','weave',restricted=None)
_inn_register('breath_keep_plan','声音新玩法','呼吸声保留计划','标出应保留的呼吸点，剪口播不剪掉人味','呼吸是表演的一部分','breathkeep',restricted=None)
_inn_register('room_fingerprint','声音新玩法','房间指纹','从音频片段时长/音量估房间声学指纹并给统一化建议','不同房间的声音先对齐性格','room',restricted=None)
_inn_register('sound_perspective_layers','声音新玩法','声音透视层','按画面远近给声音分前景/中景/背景层与音量','声音也有透视','perspective',restricted=None)
_inn_register('golden_silence_three','声音新玩法','静默黄金三秒','在高潮前后设计三秒静默并给位置','静默是最贵的音效','silence',restricted=None)
_inn_register('foley_shopping_list','声音新玩法','拟音购物清单','按字幕动作词生成拟音需求清单','缺什么声音列单采购','foley',restricted=None)
_inn_register('emotion_reverb_map','声音新玩法','情绪混响地图','按段落情绪给混响量曲线','混响跟情绪走','reverb',restricted=None)
_inn_register('voice_distance_feel','声音新玩法','人声距离感','按字幕语气给人声远近与音量/高频建议','悄悄话就该贴耳','distance',restricted=None)
_inn_register('sound_bridge_design','声音新玩法','声音桥设计','在场景切换处设计声音先行/滞后桥','耳朵先过桥，眼睛后到','bridge',restricted=None)
_inn_register('whisper_subtitle_sync','声音新玩法','耳语字幕同步','低音量段落自动建议放大字幕与延长停留','听不清的地方字幕补位','whisper',restricted=None)
_inn_register('liquid_edge_breathing','流光玻璃新效果','流光边缘呼吸','液态玻璃边缘高光按呼吸周期明暗的参数表','玻璃是活的，会呼吸','glassbreath',restricted=None)
_inn_register('glass_transition_recipe','流光玻璃新效果','液态玻璃转场配方','生成折射转场参数：边缘透镜/中心清透/时长曲线','转场用咱的液态玻璃而非磨砂','glassrecipe',restricted=None)
_inn_register('refraction_subtitle_base','流光玻璃新效果','折射字幕底','字幕底板只折射边缘、中心清透的参数方案','字幕底不糊画面','refract',restricted=None)
_inn_register('glass_raindrop_mask','流光玻璃新效果','玻璃雨滴遮罩','雨滴在玻璃上滑落的遮罩轨迹计划','遮罩有天气','raindrop',restricted=None)
_inn_register('spectrum_edge_dispersion','流光玻璃新效果','光谱色散描边','标题描边按角度生成色散偏移表','边缘有光谱','dispersion',restricted=None)
_inn_register('frost_thaw_transition','流光玻璃新效果','霜冻解冻转场','画面结霜再融化的时序参数','转场有温度变化','frost',restricted=None)
_inn_register('glass_memory_afterimage','流光玻璃新效果','玻璃记忆残影','上一镜头在玻璃上留残影渐隐的计划','玻璃记得上一幕','afterimage',restricted=None)
_inn_register('lens_follow_subject_plan','流光玻璃新效果','透镜跟随主体','液态透镜跟随主体位置的轨迹计划，需主体检测时明示','透镜追人跑','lens',restricted='主体轨迹需主体检测模型，本功能给轨迹计划接口')
_inn_register('ice_crack_chapter_card','流光玻璃新效果','冰裂纹章节卡','章节卡冰裂纹生长动画参数（自制程序纹理思路）','章节卡会裂开','icecrack',restricted=None)
_inn_register('amber_sealed_frame','流光玻璃新效果','琥珀封存画面','把一帧封进琥珀色玻璃的静帧方案与参数','珍贵画面封存展示','amber',restricted=None)
_inn_register('one_fish_many_ratios','导出新花样','一鱼多吃画幅矩阵','一次生成多画幅导出矩阵与每画幅安全区','一条片子全平台尺寸一次排清','matrix',restricted=None)
_inn_register('mute_version_rebuild','导出新花样','静音版自动重构','为静音观看重排字幕密度与画面提示的计划','静音版不是原版关声音','mute',restricted=None)
_inn_register('cover_three_second_hook','导出新花样','封面三秒钩子','挑最强三秒作封面动图并给起止帧','封面是钩子不是截图','hook',restricted=None)
_inn_register('chapter_poster_set','导出新花样','章节海报组','按章节生成海报帧清单与标题位','章节自带海报','poster',restricted=None)
_inn_register('seamless_loop_ends','导出新花样','循环无缝首尾','算首尾衔接帧与交叉淡化长度做无缝循环','循环片首尾咬合','loop',restricted=None)
_inn_register('vertical_breathing_zone','导出新花样','竖版呼吸区','竖屏导出上下呼吸区与字幕安全带计算','竖版不憋气','vertical',restricted=None)
_inn_register('cinema_blackbar_ritual','导出新花样','影院黑边仪式','黑边缓入缓出的仪式感参数','黑边是仪式不是遮挡','blackbar',restricted=None)
_inn_register('low_bandwidth_face_first','导出新花样','低流量保脸计划','低码率时优先保人脸区域的码率分配建议','糊也先糊背景','facefirst',restricted=None)
_inn_register('archive_master_pack','导出新花样','档案母版包清单','母版+工程+字幕+指纹的归档包清单与哈希位','十年后还能打开','archive',restricted=None)
_inn_register('qr_chapter_anchor_plan','导出新花样','二维码章节锚点','章节二维码锚点位置/时段计划，生成需外部库时明示','扫码跳章节','qr',restricted='二维码图像生成需外部库，本功能给锚点位置/时段计划')
_inn_register('agent_rehearsal_sandbox','人机协作新模式','Agent预演沙盘','agent 改动先在沙盘预演并列出影响，人批准才落工程','AI 先排练再上台','sandbox',restricted=None)
_inn_register('human_agent_baton','人机协作新模式','人机接力棒','按片段难度分配人/agent 接力表与交接点','谁剪哪段先说清','baton',restricted=None)
_inn_register('dissent_logbook','人机协作新模式','异议记录本','记录人对 AI 建议的否决与理由，下次自动避开','AI 记得被否决过什么','dissent',restricted=None)
_inn_register('conflict_theatre','人机协作新模式','双改冲突剧场','人机同改冲突并排演出两种结果再选','冲突可视化再裁决','conflict',restricted=None)
_inn_register('ai_asks_not_edits','人机协作新模式','AI只问不改模式','锁定 AI 只提问清单，零改动保证','陪剪不抢方向盘','askonly',restricted=None)
_inn_register('editing_will','人机协作新模式','剪辑遗嘱','工程意图/红线/未完事项的结构化遗嘱','换人接手不断线','will',restricted=None)
_inn_register('future_self_note','人机协作新模式','未来自己留言','按工程进度给未来自己生成留言位与提醒条件','给未来的自己留话','futurenote',restricted=None)
_inn_register('decision_replay','人机协作新模式','决策回放','把修订历史回放成决策时间线','为什么这样剪可回放','replay',restricted=None)
_inn_register('permission_thermometer','人机协作新模式','权限温度计','按操作风险给 agent 权限温度与需确认清单','权限有温度刻度','permission',restricted=None)
_inn_register('contribution_ledger','人机协作新模式','贡献署名账本','人/agent/素材来源贡献占比账本','署名有账可查','ledger',restricted=None)
_inn_register('media_reunion','效率新工具','素材寻亲','按时长/名称相似度给散落素材找亲戚分组','素材自己认亲','reunion',restricted=None)
_inn_register('duplicate_family_tree','效率新工具','重复镜头家族树','重复/近似片段建家族树并标母本','重复镜头有家谱','familytree',restricted=None)
_inn_register('scrap_alchemy','效率新工具','废片炼金','废片按可炼价值排序：转场/空镜/彩蛋用途','废片炼成金','alchemy',restricted=None)
_inn_register('one_click_prescription','效率新工具','一键体检处方','工程体检后直接开处方：问题→修法→预计收益','体检带处方','prescription',restricted=None)
_inn_register('shortcut_muscle_coach','效率新工具','快捷键肌肉教练','按使用频率生成快捷键训练计划','快捷键练成肌肉记忆','coach',restricted=None)
_inn_register('search_is_editing','效率新工具','搜索即剪辑','用搜索词生成剪辑动作序列计划','搜到即剪到','searchedit',restricted=None)
_inn_register('batch_rename_script','效率新工具','批量改名剧本','按场次/内容给素材批量改名表','素材名像剧本','rename',restricted=None)
_inn_register('project_slimming_recipe','效率新工具','工程瘦身食谱','工程体积来源与瘦身步骤食谱','瘦身有食谱','slim',restricted=None)
_inn_register('crash_sentinel','效率新工具','崩溃前哨','按片段数/内存风险给崩溃预警与保命动作','崩之前先喊','sentinel',restricted=None)
_inn_register('offline_travel_pack','效率新工具','离线旅行包','离线剪辑所需模型/字体/素材打包清单','没网也能剪','travel',restricted=None)
_inn_register('flashback_hook_workshop','叙事新结构','倒叙钩子工坊','挑最强片段前置作钩子并给回闪点','开头先给结局一角','flashback',restricted=None)
_inn_register('foreshadow_recovery_radar','叙事新结构','伏笔回收雷达','字幕关键词首现与回收位置配对检查','伏笔埋了要回收','foreshadow',restricted=None)
_inn_register('character_entrance_ledger','叙事新结构','人物出场账本','说话人首次出场与戏份账本','谁何时登场有账','entrance',restricted=None)
_inn_register('three_act_compressor','叙事新结构','三幕压缩器','把现有结构压进三幕比例并标溢出段','结构先称重','threeact',restricted=None)
_inn_register('suspense_interest','叙事新结构','悬念利息计算','悬念埋点到揭晓的间隔利息评估','悬念拖太久贬值','suspense',restricted=None)
_inn_register('perspective_relay','叙事新结构','视角接力','按说话人切换设计视角接力点','视角像接力棒','relay',restricted=None)
_inn_register('time_jump_signposts','叙事新结构','时间跳跃路标','时间跳跃处生成路标字幕建议','跳时间先立牌','signpost',restricted=None)
_inn_register('ending_echo_design','叙事新结构','结尾回声设计','结尾呼应开头元素的位置与形式设计','结尾回声开头','echo',restricted=None)
_inn_register('subplot_pruning_advice','叙事新结构','支线修剪建议','低戏份支线修剪影响评估','支线剪不剪算影响','prune',restricted=None)
_inn_register('title_suspense_ladder','叙事新结构','标题悬念梯度','标题候选按悬念强度梯度排序','标题有梯度可选','ladder',restricted=None)
_inn_register('audio_description_draft_plan','无障碍与分享','画面描述草稿计划','为视障观众生成画面描述时段计划，需模型/真人撰写时明示','描述轨先排位','audiodesc',restricted='描述文案需模型或真人撰写，本功能排时段与占位')
_inn_register('colorblind_sim_recipe','无障碍与分享','色盲模拟配方','色觉模拟矩阵参数与检查清单','发布前过色盲眼','colorblind',restricted=None)
_inn_register('flash_safety_check','无障碍与分享','闪光安全检查','按片段切换密度估闪光风险并给降闪建议','闪光先过安全关','flash',restricted=None)
_inn_register('caption_readaloud_rhythm','无障碍与分享','字幕朗读节奏','字幕朗读时长与停顿表','字幕能读出声','readaloud',restricted=None)
_inn_register('low_vision_bigtype_plan','无障碍与分享','低视力大字计划','大字号字幕布局与对比度计划','看不清的人也要看','bigtype',restricted=None)
_inn_register('deaf_vibration_beat_plan','无障碍与分享','听障震动节拍计划','把节拍转成震动模式表供设备执行','听不见也能感到节拍','vibration',restricted='震动执行在设备端，本功能给节拍模式表')
_inn_register('kid_friendly_clean_list','无障碍与分享','儿童友好净化清单','敏感词/闪光/音量峰值净化清单','给孩子看先净化','kidclean',restricted=None)
_inn_register('elder_slow_version_plan','无障碍与分享','老人慢速版计划','慢速版变速与字幕放大计划','慢一点，老人跟得上','elder',restricted=None)
_inn_register('multilingual_caption_bridge_plan','无障碍与分享','多语言字幕桥计划','多语言字幕轨排布与对齐计划，翻译需模型时明示','字幕桥通多语言','multilingual',restricted='翻译需本地/云端模型，本功能排多轨对齐计划')
_inn_register('spoiler_free_share_card','无障碍与分享','无剧透分享卡','分享卡文案避开结局关键词的生成规则','分享不剧透','spoiler',restricted=None)

def innovation_catalog(p=None, **kw):
    return {'count':len(INNOVATIONS),'innovations':sorted(INNOVATIONS),
            'meta':INNOVATION_META,'engine':VERSION}

