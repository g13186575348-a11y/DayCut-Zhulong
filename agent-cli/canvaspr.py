#!/usr/bin/env python3
"""DayCut·烛龙 v3.2.1 agent CLI (legacy name canvaspr) — same engine as GUI."""
VERSION = "3.2.1"
import argparse, json, math, os, re, subprocess, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))
# B-07: engine/ai import deferred until after argparse succeeds, so
# --help / unknown command / unknown flag never pay engine import or
# any probe. Choice lists below mirror engine constants (kept in sync;
# engine re-validates on the real operation path).
engine = None
ai_mod = None
asr_mod = None
KF_CHANNELS = ("opacity", "volume", "x", "y", "scale")
KF_EASES = ("linear", "ease_in", "ease_out", "ease_in_out", "hold")
TRANSITION_TYPES = ("cross_dissolve", "fade", "fadeblack", "fadewhite",
                    "slideleft", "slideright", "slideup", "slidedown",
                    "wipeleft", "wiperight", "circleopen", "pixelize",
                    "acrossfade")

def _load_backend():
    global engine, ai_mod
    if engine is None:
        import engine as _e
        import ai as _a
        engine, ai_mod = _e, _a

def _load_asr():
    global asr_mod
    if asr_mod is None:
        import asr as _asr
        asr_mod = _asr
    return asr_mod

smart_mod = None
def _load_smart():
    global smart_mod
    if smart_mod is None:
        import smart as _smart
        smart_mod = _smart
    return smart_mod

SESSION_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".session.json")

# ---- --json contract: argparse errors + semantic errors, in Chinese ----
# _JSON_MODE is pre-scanned from argv before parsing, so even a
# misplaced --json (after the subcommand, where argparse rejects it)
# still produces pure JSON on stdout instead of usage on stderr.
_JSON_MODE = False
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

def _scan_json_mode(argv):
    for tok in argv:
        if tok == "--":
            break
        if tok == "--json" or tok.startswith("--json="):
            return True
    return False

def finite_float(value):
    """argparse type: a finite number. NaN/Infinity are rejected here
    (Chinese, JSON-wrapped by the parser) instead of reaching the
    engine, where they used to crash or be silently clamped."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(f"需要数字，收到 {value!r}")
    if not math.isfinite(f):
        raise argparse.ArgumentTypeError(
            f"数值须为有限数字，不能填 {value}（NaN/Infinity 不可用）")
    return f

_TYPE_ZH = {"NoneType": "空值（null）", "str": "字符串", "int": "数字",
            "float": "数字", "bool": "布尔值", "list": "数组",
            "dict": "对象", "tuple": "数组", "bytes": "字节串"}

def _type_zh(v):
    return _TYPE_ZH.get(type(v).__name__, type(v).__name__)

_ARG_NAME_ZH = {"cmd": "命令", "sub": "子命令", "ksub": "子命令"}

def translate_argparse_error(message):
    """argparse's English messages -> Chinese, keeping the details
    (which argument, what value, what choices)."""
    msg = str(message).strip()
    m = re.match(r"the following arguments are required: (.+)$", msg)
    if m:
        names = ", ".join(_ARG_NAME_ZH.get(n.strip(), n.strip())
                          for n in m.group(1).split(","))
        return f"缺少必填参数：{names}（用 --help 查看用法）"
    m = re.match(r"argument (\S+): invalid choice: (.+?) \(choose from (.+)\)$", msg)
    if m:
        name = _ARG_NAME_ZH.get(m.group(1), m.group(1))
        return f"参数 {name} 取值非法：{m.group(2)}，可选：{m.group(3)}"
    m = re.match(r"argument (\S+): invalid (int|float) value: (.+)$", msg)
    if m:
        kind = "整数" if m.group(2) == "int" else "数字"
        return f"参数 {m.group(1)} 需要{kind}，收到 {m.group(3)}"
    m = re.match(r"unrecognized arguments: (.+)$", msg)
    if m:
        hint = ("（--json 与 --project 须放在子命令之前，"
                "例如 canvaspr --json project info）"
                if "--json" in m.group(1) or "--project" in m.group(1)
                else "（用 --help 查看用法）")
        return f"无法识别的参数：{m.group(1)}{hint}"
    m = re.match(r"argument (\S+): expected one argument$", msg)
    if m:
        return f"参数 {m.group(1)} 缺少取值"
    m = re.match(r"argument (\S+): expected at (most|least) one argument$", msg)
    if m:
        return f"参数 {m.group(1)} 取值个数不对"
    m = re.match(r"ambiguous option: (\S+) could match (.+)$", msg)
    if m:
        return f"参数 {m.group(1)} 不明确，可能指 {m.group(2)}，请写全"
    m = re.match(r"argument (\S+): (.+)$", msg)
    if m:
        rest = m.group(2)
        if _CJK_RE.search(rest):
            return f"参数 {m.group(1)}：{rest}"
        return f"参数 {m.group(1)} 有误：{rest}"
    if _CJK_RE.search(msg):
        return msg
    return f"参数有误：{msg}（用 --help 查看用法）"

class JsonAwareParser(argparse.ArgumentParser):
    """Every parser in the tree (subparsers inherit this class):
    in --json mode an argparse error is pure JSON on stdout with a
    non-zero exit; otherwise the usual usage text on stderr."""
    def __init__(self, *a, **kw):
        kw.setdefault("allow_abbrev", False)
        super().__init__(*a, **kw)
    def error(self, message):
        if _JSON_MODE:
            print(json.dumps({"ok": False, "code": "usage",
                              "error": translate_argparse_error(message)},
                             ensure_ascii=False))
            sys.exit(2)
        super().error(message)

_ERRNO_ZH = {
    1: "操作不被允许", 2: "文件不存在", 13: "权限不足，无法访问",
    17: "文件已存在", 18: "跨磁盘/分区移动不支持", 20: "路径不是目录",
    21: "路径是目录，不是文件", 22: "参数无效", 24: "打开的文件过多",
    26: "文件正被使用", 28: "磁盘空间不足", 30: "文件系统只读",
    32: "管道已断开", 36: "文件名过长", 39: "目录非空",
    40: "符号链接层数过多", 101: "网络不可达",
    110: "连接超时", 111: "连接被拒绝（目标服务可能未运行）",
}
_STRERROR_ZH = {
    "No such file or directory": "文件或目录不存在",
    "Is a directory": "路径是目录，不是文件",
    "Not a directory": "路径不是目录",
    "Permission denied": "权限不足",
    "File exists": "文件已存在",
    "No space left on device": "磁盘空间不足",
    "Invalid argument": "参数无效",
    "Connection refused": "连接被拒绝（目标服务可能未运行）",
    "Connection timed out": "连接超时",
    "Name or service not known": "域名解析失败",
    "Temporary failure in name resolution": "域名解析失败",
}

def _translate_message(msg):
    """Known English exception messages -> Chinese, or None."""
    m = re.search(r"cannot convert float (NaN|infinity|-infinity) to integer", msg)
    if m:
        return f"数值非法：{m.group(1)} 不是有限数字，不能用作时间/帧数，请填有限数字"
    m = re.search(r"could not convert string to (float|int): (.+)$", msg)
    if m:
        kind = "数字" if m.group(1) == "float" else "整数"
        return f"数值格式不对：{m.group(2)} 不是{kind}，请填{kind}"
    m = re.search(r"invalid literal for int\(\) with base \d+: (.+)$", msg)
    if m:
        return f"整数格式不对：{m.group(1)} 不是整数"
    m = re.search(r"(?:float|int)\(\) argument must be .*not '(\w+)'", msg)
    if m:
        got = _TYPE_ZH.get(m.group(1), m.group(1))
        return f"数值类型不对：应为数字，收到{got}，请填有限数字"
    m = re.search(r"'(\w+)' object has no attribute '(\w+)'", msg)
    if m:
        got = _TYPE_ZH.get(m.group(1), m.group(1))
        return (f"数据格式不对：有一项是{got}，缺少 {m.group(2)} 字段"
                f"（patch ops 每项须为对象，工程/字幕文件结构请检查）")
    m = re.search(r"module '([\w.]+)' has no attribute '(\w+)'", msg)
    if m:
        return f"内部模块 {m.group(1)} 缺少 {m.group(2)}，请更新 DayCut 后重试"
    m = re.search(r"'(\w+)' object is not (subscriptable|iterable|callable)", msg)
    if m:
        got = _TYPE_ZH.get(m.group(1), m.group(1))
        return f"数据格式不对：{got} 不能这样使用，请检查 JSON 结构"
    m = re.search(r"argument of type '(\w+)' is not iterable", msg)
    if m:
        got = _TYPE_ZH.get(m.group(1), m.group(1))
        return f"数据格式不对：应为数组，收到{got}"
    m = re.search(r"unsupported operand type\(s\) for (\S+): '(\w+)' and '(\w+)'", msg)
    if m:
        return (f"数据类型不对：{_TYPE_ZH.get(m.group(2), m.group(2))}与"
                f"{_TYPE_ZH.get(m.group(3), m.group(3))}不能做 {m.group(1)} 运算，请检查数值字段")
    m = re.search(r"'(\w+)' not supported between instances of '(\w+)' and '(\w+)'", msg)
    if m:
        return "数据类型不对：数值字段混入了非数字，请检查"
    if re.search(r"(list|string|tuple) index out of range", msg):
        return "下标越界：要找的项不存在，请先 list 查看现有项"
    m = re.search(r"too many values to unpack \(expected (\d+)", msg)
    if m:
        return f"字段数量不对：应为 {m.group(1)} 个，实际更多，请检查该行格式"
    m = re.search(r"not enough values to unpack \(expected (\d+), got (\d+)\)", msg)
    if m:
        return f"字段数量不对：应为 {m.group(1)} 个，实际 {m.group(2)} 个，请检查该行格式"
    if "maximum recursion depth" in msg:
        return "数据嵌套过深，超出解析上限，请检查文件结构"
    if "Out of range float values are not JSON compliant" in msg:
        return "数据含非法数值（NaN/Infinity），无法输出 JSON，请检查工程数值字段"
    m = re.search(r"'([\w-]+)' codec can't decode byte .*position (\d+)", msg)
    if m:
        return f"文件编码不是 {m.group(1)}，无法解码（第 {m.group(2)} 字节附近），请转存为 UTF-8 后重试"
    m = re.search(r"No module named '([\w.]+)'", msg)
    if m:
        return f"缺少运行模块 {m.group(1)}，请重装 DayCut 或检查运行环境"
    if re.search(r"(float |integer )?division by zero|modulo by zero", msg):
        return "除数不能为零，请检查时长/帧率等数值"
    if "math domain error" in msg:
        return "数值超出可计算范围，请检查参数"
    if "int too large to convert to float" in msg or "too large" in msg and "Overflow" in msg:
        return "数值过大，超出可处理范围，请填合理数值"
    m = re.search(r"unhashable type: '(\w+)'", msg)
    if m:
        return f"数据格式不对：{_TYPE_ZH.get(m.group(1), m.group(1))}不能用作标识，请检查 id 字段"
    m = re.search(r"object of type '(\w+)' has no len\(\)", msg)
    if m:
        return f"数据格式不对：{_TYPE_ZH.get(m.group(1), m.group(1))}没有长度，请检查数组字段"
    m = re.search(r"'(\w+)' object cannot be interpreted as an integer", msg)
    if m:
        return f"数值类型不对：应为整数，收到{_TYPE_ZH.get(m.group(1), m.group(1))}"
    if "can only concatenate str" in msg:
        return "数据类型不对：文本字段混入了非文本，请检查"
    if "sequence item" in msg and "expected str" in msg:
        return "数据类型不对：文本数组里混入了非文本项，请检查"
    m = re.search(r"\[Errno (\d+)\] ([^:]+)(?:: (.+))?$", msg)
    if m:
        errno_no, strerror, path = int(m.group(1)), m.group(2), m.group(3)
        base = _ERRNO_ZH.get(errno_no) or _STRERROR_ZH.get(strerror) or "文件/系统操作失败"
        return f"{base}：{path}" if path else f"{base}（错误码 {errno_no}）"
    for en, zh in _STRERROR_ZH.items():
        if en in msg:
            return zh + "，请检查路径或目标服务"
    return None

_JSON_MSG_ZH = [
    ("Expecting property name", "属性名须用双引号括起"),
    ("Expecting value", "缺少值"),
    ("Expecting ',' delimiter", "缺少逗号分隔"),
    ("Expecting ':' delimiter", "缺少冒号分隔"),
    ("Extra data", "JSON 后有多余内容"),
    ("Unterminated string", "字符串未闭合"),
    ("Invalid control character", "含非法控制字符"),
    ("Invalid \\escape", "含非法转义"),
]

def _scrub_english(msg):
    """Chinese engine messages sometimes embed a raw English strerror
    or exception fragment in parentheses; translate those fragments
    in place, keeping the engine's own wording and paths."""
    for en, zh in _STRERROR_ZH.items():
        msg = msg.replace(en, zh)
    msg = re.sub(r"cannot convert float (NaN|infinity|-infinity) to integer",
                 r"数值非法：\1 不是有限数字", msg)
    msg = re.sub(r"could not convert string to (?:float|int): ('[^']*')",
                 r"\1 不是数字", msg)
    msg = re.sub(r"invalid literal for int\(\) with base \d+: ('[^']*')",
                 r"\1 不是整数", msg)
    msg = re.sub(r"'(\w+)' object has no attribute '(\w+)'",
                 r"数据格式不对（缺少 \2 字段）", msg)
    msg = re.sub(r"\[Errno \d+\] ", "", msg)
    return msg

def translate_error(e):
    """Top-level CLI error translation: any exception (or message)
    becomes a Chinese, actionable error. Already-Chinese engine/AI
    messages pass through untouched; key details (paths, values,
    field names) are kept."""
    if isinstance(e, json.JSONDecodeError):
        detail = next((zh for en, zh in _JSON_MSG_ZH if en in e.msg),
                      "JSON 语法有误")
        return (f"文件不是合法 JSON（第 {e.lineno} 行第 {e.colno} 列：{detail}），"
                f"请检查文件内容")
    if isinstance(e, UnicodeDecodeError):
        return (f"文件编码不是 UTF-8，无法解码（第 {e.start} 字节附近），"
                f"请转存为 UTF-8 后重试")
    if isinstance(e, KeyError):
        key = e.args[0] if e.args else ""
        return f"缺少必填字段：{key}" if key != "" else "缺少必填字段"
    if isinstance(e, OSError):
        path = getattr(e, "filename2", None) or getattr(e, "filename", None)
        base = _ERRNO_ZH.get(e.errno) if e.errno else None
        if base:
            return f"{base}：{path}" if path else base
        if path:
            return f"文件操作失败：{path}（{_STRERROR_ZH.get(e.strerror or '', e.strerror or e)}）"
    if isinstance(e, RecursionError):
        return "数据嵌套过深，超出解析上限，请检查文件结构"
    if isinstance(e, MemoryError):
        return "内存不足，操作已中止，请关掉占用内存的程序后重试"
    if isinstance(e, ZeroDivisionError):
        return "除数不能为零，请检查时长/帧率等数值"
    if type(e).__name__ == "TimeoutExpired":
        return "操作超时，已中止，请重试或减小工程规模"
    if type(e).__name__ == "URLError":
        reason = getattr(e, "reason", e)
        return f"网络连接失败：{translate_error(reason)}"
    msg = str(e).strip()
    if not msg:
        return f"操作失败（{type(e).__name__}），请检查参数后重试"
    if _CJK_RE.search(msg):
        return _scrub_english(msg)
    translated = _translate_message(msg)
    if translated:
        return translated
    return f"操作失败：{msg}（请检查参数后重试）"

def _reject_patch_constant(name):
    raise ValueError(f"patch 文件含非法数值 {name}，请填有限数字")

def _validate_patch_ops(ops):
    """CLI-side shape check so patch garbage gets a precise Chinese
    error instead of an engine AttributeError."""
    if not isinstance(ops, list):
        raise ValueError(f"patch 文件须为 ops JSON 数组，收到{_type_zh(ops)}")
    for i, op in enumerate(ops, 1):
        if not isinstance(op, dict):
            raise ValueError(f"patch 第 {i} 项格式不对：应为对象，收到{_type_zh(op)}")
        if "op" not in op:
            raise ValueError(f"patch 第 {i} 项缺少 op 字段")
        if not isinstance(op["op"], str) or not op["op"].strip():
            raise ValueError(f"patch 第 {i} 项 op 字段须为非空字符串，收到{_type_zh(op['op'])}")
    return ops


def parse_speed_curve(text):
    """--speed-curve "0:1,0.5:2,1:0.5"（归一时间:倍速）-> 点数组。"""
    pts = []
    for part in str(text).split(","):
        part = part.strip()
        if not part:
            continue
        if ":" not in part:
            raise ValueError(f"速度曲线格式不对：{part!r}（应为 时间:倍速，如 0:1,0.5:2,1:0.5）")
        a, b = part.split(":", 1)
        try:
            pts.append({"t": finite_float(a), "speed": finite_float(b)})
        except Exception:
            raise ValueError(f"速度曲线数值不对：{part!r}（时间 0~1、倍速为有限数字）")
    if not pts:
        raise ValueError("速度曲线不能为空（格式 0:1,0.5:2,1:0.5）")
    return pts

def parse_mask(text):
    """--mask rect:0.1,0.1,0.8,0.8,feather=0.05,invert -> 蒙版 dict。"""
    if ":" not in str(text):
        raise ValueError("蒙版格式不对（应为 rect:0.1,0.1,0.8,0.8,feather=0.05，可加 ,invert）")
    shape, rest = str(text).split(":", 1)
    shape = shape.strip()
    if shape not in ("rect", "circle", "linear"):
        raise ValueError(f"蒙版形状只支持 rect/circle/linear（收到 {shape}）")
    nums, feather, invert = [], 0.0, False
    for part in rest.split(","):
        part = part.strip()
        if not part:
            continue
        if part == "invert":
            invert = True
        elif part.startswith("feather="):
            try:
                feather = finite_float(part[len("feather="):])
            except Exception:
                raise ValueError(f"蒙版 feather 数值不对：{part!r}")
        else:
            try:
                nums.append(finite_float(part))
            except Exception:
                raise ValueError(f"蒙版坐标数值不对：{part!r}（x,y,w,h 为归一数值）")
    if len(nums) != 4:
        raise ValueError(f"蒙版须给 x,y,w,h 四个归一坐标（收到 {len(nums)} 个）")
    return {"shape": shape, "x": nums[0], "y": nums[1], "w": nums[2],
            "h": nums[3], "feather": feather, "invert": invert}

def parse_chroma(text):
    """--chroma 00ff00:0.3:0.1（颜色:similarity:blend）-> 色键 dict。"""
    parts = [x.strip() for x in str(text).split(":")]
    if not (1 <= len(parts) <= 3) or not re.fullmatch(r"#?[0-9A-Fa-f]{6}", parts[0]):
        raise ValueError("色键格式不对（应为 00ff00:0.3:0.1，颜色为 6 位十六进制）")
    try:
        sim = finite_float(parts[1]) if len(parts) > 1 else 0.3
        blend = finite_float(parts[2]) if len(parts) > 2 else 0.1
    except Exception:
        raise ValueError("色键 similarity/blend 须为有限数字（0~1）")
    return {"color": "#" + parts[0].lstrip("#").lower(),
            "similarity": sim, "blend": blend}

# ---- skill install（借鉴 BaoCut skill install 概念，自研实现）----
# 把剪辑手册 SKILL.md 装进智能体技能目录，一键可发现；默认
# ~/.agents/skills/daycut 与 ~/.claude/skills/daycut，--dir 指定别处。
# 复制带标记文件，重复安装=升级；目标已有非 DayCut 内容拒绝覆盖。

def _skill_source():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "SKILL.md")

def _skill_sha(path):
    import hashlib
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()

def _skill_targets(dirs):
    if dirs:
        return [os.path.join(os.path.abspath(os.path.expanduser(d)), "daycut")
                for d in dirs]
    home = os.path.expanduser("~")
    return [os.path.join(home, ".agents", "skills", "daycut"),
            os.path.join(home, ".claude", "skills", "daycut")]

def _is_our_skill(dest):
    marker = os.path.join(dest, ".daycut-skill.json")
    if os.path.exists(marker):
        return True
    md = os.path.join(dest, "SKILL.md")
    if os.path.isfile(md):
        try:
            with open(md, encoding="utf-8") as f:
                return "name: daycut" in f.read(512)
        except OSError:
            return False
    return False

def install_skill(dirs=None, link=False, force=False):
    src = _skill_source()
    if not os.path.isfile(src):
        raise ValueError(f"剪辑手册缺失：{src}（安装包不完整，请重装 DayCut）")
    sha = _skill_sha(src)
    installed = []
    for dest in _skill_targets(dirs):
        if os.path.lexists(dest) and not _is_our_skill(dest) and not force:
            raise ValueError(
                f"目标已存在且不是 DayCut 手册，拒绝覆盖：{dest}"
                "（确认要覆盖加 --force，或用 --dir 换目录）")
        mode = "copy"
        if link:
            try:
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if os.path.islink(dest):
                    os.remove(dest)
                elif os.path.isdir(dest):
                    import shutil; shutil.rmtree(dest)
                os.symlink(os.path.dirname(src), dest,
                           target_is_directory=True)
                mode = "link"
            except OSError:
                mode = "copy"  # Windows 无权限建链接时退回复制，不假装
        if mode == "copy":
            if os.path.islink(dest):
                os.remove(dest)
            os.makedirs(dest, exist_ok=True)
            import shutil
            shutil.copyfile(src, os.path.join(dest, "SKILL.md"))
            with open(os.path.join(dest, ".daycut-skill.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"app": "DayCut·烛龙", "skill": "daycut",
                           "source": src, "sha256": sha}, f,
                          ensure_ascii=False, indent=2)
        installed.append({"dir": dest, "mode": mode,
                          "skill_md": os.path.join(dest, "SKILL.md")})
    return {"skill": "daycut", "source": src, "sha256": sha,
            "installed": installed,
            "hint": "智能体重启/新会话后按 name: daycut 发现手册；"
                    "手册更新后重跑 skill install 即升级"}

def skill_status(dirs=None):
    src = _skill_source()
    src_sha = _skill_sha(src) if os.path.isfile(src) else None
    out = []
    for dest in _skill_targets(dirs):
        md = os.path.join(dest, "SKILL.md")
        entry = {"dir": dest, "installed": os.path.isfile(md),
                 "link": os.path.islink(dest)}
        if entry["installed"]:
            entry["sha256"] = _skill_sha(md)
            entry["up_to_date"] = entry["sha256"] == src_sha
        out.append(entry)
    return {"skill": "daycut", "source": src, "source_sha256": src_sha,
            "targets": out}

def emit(obj, as_json, human=None):
    if as_json:
        # allow_nan=False: NaN/Infinity in data must become a Chinese
        # error, never invalid JSON on stdout.
        print(json.dumps({"ok": True, **obj} if isinstance(obj, dict) else {"ok": True, "result": obj},
                         ensure_ascii=False, indent=2, allow_nan=False))
    elif human is not None:
        print(human)
    else:
        try:
            print(json.dumps(obj, ensure_ascii=False, indent=2,
                             allow_nan=False))
        except ValueError:
            raise ValueError("数据含非法数值（NaN/Infinity），无法输出，请检查工程数值字段")

# Exit codes (documented in SKILL.md): 0 ok / 1 error / 2 usage /
# 3 revision conflict / 4 file-or-permission / 5 network-or-timeout /
# 130 interrupted. Agents can branch without parsing Chinese text.
def classify_error(e):
    name = type(e).__name__
    msg = str(e)
    if name == "ConflictError" or "revision" in msg and "冲突" in msg:
        return 3, "conflict"
    if isinstance(e, (FileNotFoundError, PermissionError, IsADirectoryError,
                      NotADirectoryError)):
        return 4, "io_error"
    if isinstance(e, OSError) and e.errno in (2, 13, 20, 21, 28, 30):
        return 4, "io_error"
    if "文件不存在" in msg or "工程文件不存在" in msg:
        return 4, "io_error"
    if name in ("TimeoutExpired", "URLError", "TimeoutError",
                "ConnectionError"):
        return 5, "network"
    return 1, "error"

def fail(msg, as_json):
    text = translate_error(msg)
    code, code_name = classify_error(msg) if isinstance(msg, BaseException) \
        else (1, "error")
    if as_json:
        print(json.dumps({"ok": False, "code": code_name, "error": text},
                         ensure_ascii=False))
    else:
        print(f"错误：{text}", file=sys.stderr)
    sys.exit(code)

def write_session(project_path):
    """Atomic session write: a killed CLI must not leave a torn
    .session.json that every later command then chokes on."""
    tmp = SESSION_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"project": os.path.abspath(
            os.path.expanduser(project_path))}, f, ensure_ascii=False)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, SESSION_FILE)

def resolve_project(args):
    p = getattr(args, "project", None) or os.environ.get("CANVASPR_PROJECT")
    if not p and os.path.exists(SESSION_FILE):
        try:
            with open(SESSION_FILE, encoding="utf-8") as f:
                p = json.load(f).get("project")
        except Exception:
            raise ValueError(
                f"会话文件损坏：{SESSION_FILE}。请用 --project <path> "
                "指定工程，或重新 session set --project <path>。")
    if not p: raise ValueError("未指定工程：用 --project <path> 或先 session set --project <path>")
    return os.path.expanduser(p)

def load(args):
    path = resolve_project(args)
    return path, engine.load_project(path)

def save(path, proj):
    return engine.save_project(proj, path)

def build_parser():
    ap = JsonAwareParser(prog="canvaspr", description="DayCut·烛龙自研剪辑软件 agent CLI（真后端：与 GUI 共用 engine；canvaspr 为旧名别名）")
    ap.add_argument("--json", action="store_true", help="结构化 JSON 输出（也可放在子命令之后）")
    ap.add_argument("--version", action="store_true", help="打印版本后退出")
    ap.add_argument("--project", help="工程 JSON 路径（或环境变量 CANVASPR_PROJECT / session）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("commands", help="发现：列出全部命令路径与说明（不加载引擎）")

    sk = sub.add_parser("skill", help="剪辑手册：装进智能体技能目录一键可发现")
    sks = sk.add_subparsers(dest="sub", required=True)
    ski = sks.add_parser("install", help="安装/升级手册到 ~/.agents/skills 与 ~/.claude/skills")
    ski.add_argument("--dir", action="append",
                     help="技能根目录（可重复；缺省两个默认目录，手册装到其 daycut/ 下）")
    ski.add_argument("--link", action="store_true",
                     help="建链接代替复制（随软件更新；建不了自动退回复制）")
    ski.add_argument("--force", action="store_true",
                     help="覆盖目标处非 DayCut 的已有内容")
    skst = sks.add_parser("status", help="手册安装状态（是否装、是否最新）")
    skst.add_argument("--dir", action="append", help="技能根目录（可重复）")

    sub.add_parser("info", help="探针：引擎/ffmpeg/ffprobe/字体/AI 状态（先探后改）")
    sub.add_parser("tools", help="探针：ffmpeg/ffprobe 探测与缺失引导")
    ins = sub.add_parser("insight", help="洞察：百版迭代只读分析能力（list 列全部/run 跑一个）")
    inss = ins.add_subparsers(dest="sub", required=True)
    inss.add_parser("list", help="列出全部洞察能力名")
    irun = inss.add_parser("run", help="跑一个洞察能力（只读，不改工程）")
    irun.add_argument("name", help="能力名（insight list 查看）")
    irun.add_argument("--args", default="{}", help="JSON 对象参数，如 {\"max_cps\": 15}")
    inn = sub.add_parser("innovate", help="百新创新：100 个新功能/新玩法（list 列全部/run 跑一个，只读计划）")
    inns = inn.add_subparsers(dest="sub", required=True)
    inns.add_parser("list", help="列出全部 100 个创新（名字/玩法/为什么新）")
    nrun = inns.add_parser("run", help="跑一个创新，输出结构化计划（只读，不改工程）")
    nrun.add_argument("name", help="创新 id（innovate list 查看）")
    nrun.add_argument("--args", default="{}", help="JSON 对象参数，如 {\"seed\": 53}")
    ai_ = sub.add_parser("ai", help="本地 AI（Ollama 自动接入/云端备用）")
    ais = ai_.add_subparsers(dest="sub", required=True)
    ais.add_parser("status", help="AI 状态：探测 Ollama、自动选模型、引导")
    ag = ais.add_parser("generate", help="AI 生成：title 标题文案/subtitle 字幕文案/advice 剪辑建议")
    ag.add_argument("--kind", default="title", choices=["title", "subtitle", "advice"])
    ag.add_argument("--topic", default="")
    aset = ais.add_parser("settings", help="AI 设置（手动模型不被自动探测覆盖）")
    aset.add_argument("--enabled", type=int, choices=[0, 1])
    aset.add_argument("--auto-probe", type=int, choices=[0, 1])
    aset.add_argument("--auto-select", type=int, choices=[0, 1])
    aset.add_argument("--endpoint")
    aset.add_argument("--model", help="手动指定模型；传空字符串恢复自动选")
    aset.add_argument("--cloud-enabled", type=int, choices=[0, 1])
    aset.add_argument("--cloud-endpoint")
    aset.add_argument("--cloud-model")
    aset.add_argument("--cloud-key")
    apull = ais.add_parser("pull", help="一键拉取模型（同步等待拉完才返回，进度打 stderr；GUI 内为后台）")
    apull.add_argument("--model", default="qwen2.5:7b")
    apull.add_argument("--timeout", type=finite_float, default=3600, help="拉取超时秒数")
    pr = sub.add_parser("probe", help="探针：ffprobe 媒体文件"); pr.add_argument("file")

    pj = sub.add_parser("project", help="工程"); pjs = pj.add_subparsers(dest="sub", required=True)
    n = pjs.add_parser("new", help="新建工程"); n.add_argument("--name", default="未命名工程")
    n.add_argument("--width", type=int, default=1280); n.add_argument("--height", type=int, default=720)
    n.add_argument("--fps", type=int, default=30); n.add_argument("--fps-num", type=int); n.add_argument("--fps-den", type=int, default=1)
    n.add_argument("--out", required=True)
    pjs.add_parser("info", help="工程信息")
    pjs.add_parser("compact", help="工程 compact 摘要（agent 快速读工程）")
    pset = pjs.add_parser("set", help="设工程参数（主轨磁吸开关）")
    pset.add_argument("--magnetic", dest="magnetic", action="store_true",
                      default=None, help="开启主轨磁吸（移动/删除/裁切自动贴紧）")
    pset.add_argument("--no-magnetic", dest="magnetic", action="store_false",
                      help="关闭主轨磁吸（恢复自由摆放）")
    cv = sub.add_parser("canvas", help="画布比例/尺寸"); cvs = cv.add_subparsers(dest="sub", required=True)
    cvp = cvs.add_parser("preset", help="按比例预设切换画布（保持长边，片段相对适配）")
    cvp.add_argument("--ratio", required=True,
                     choices=["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"])
    cvset = cvs.add_parser("set", help="按像素尺寸切换画布")
    cvset.add_argument("--width", type=int); cvset.add_argument("--height", type=int)
    em = pjs.add_parser("export-mlt", help="导出 MLT XML 工程互换文件"); em.add_argument("--out", required=True)

    md = sub.add_parser("media", help="媒体池"); mds = md.add_subparsers(dest="sub", required=True)
    a = mds.add_parser("add", help="导入媒体"); a.add_argument("file")
    mds.add_parser("list", help="媒体列表")
    mr = mds.add_parser("remove", help="从媒体池移除（被片段引用时拒绝）"); mr.add_argument("--id", required=True)
    cu = mds.add_parser("cut", help="无损切分一段（stream copy，关键帧对齐）")
    cu.add_argument("--file", required=True); cu.add_argument("--start", type=finite_float, required=True)
    cu.add_argument("--end", type=finite_float, required=True); cu.add_argument("--out", required=True)
    wf = mds.add_parser("waveform", help="生成/读取音频波形峰值（带缓存）")
    wf.add_argument("--media", required=True); wf.add_argument("--buckets", type=int, default=200)
    px = mds.add_parser("proxy", help="生成低清代理（预览用，导出仍用原片）")
    px.add_argument("--media", required=True); px.add_argument("--height", type=int, default=360)
    bt = mds.add_parser("beats", help="节拍点检测（PCM 能量 onset，返回节拍秒+BPM）")
    bt.add_argument("--id", required=True, help="媒体 id")
    bt.add_argument("--apply-markers", action="store_true",
                    help="把节拍写入标记点（label=节拍）并缓存 project.beats")

    cl = sub.add_parser("clip", help="片段"); cls = cl.add_subparsers(dest="sub", required=True)
    a = cls.add_parser("add", help="加片段上轨"); a.add_argument("--media", required=True)
    a.add_argument("--track", default="V1"); a.add_argument("--start", type=finite_float, default=0)
    a.add_argument("--in", dest="in_point", type=finite_float, default=0); a.add_argument("--out", dest="out_point", type=finite_float)
    a.add_argument("--speed", type=finite_float, default=1); a.add_argument("--volume", type=finite_float, default=1)
    a.add_argument("--opacity", type=finite_float, default=1)
    t = cls.add_parser("trim", help="修剪片段入出点"); t.add_argument("--id", required=True)
    t.add_argument("--in", dest="in_point", type=finite_float); t.add_argument("--out", dest="out_point", type=finite_float)
    s = cls.add_parser("split", help="分割片段（Blade）"); s.add_argument("--id", required=True); s.add_argument("--at", type=finite_float, required=True)
    mv = cls.add_parser("move", help="移动片段"); mv.add_argument("--id", required=True)
    mv.add_argument("--start", type=finite_float, required=True); mv.add_argument("--track")
    r = cls.add_parser("remove", help="删除片段"); r.add_argument("--id", required=True); r.add_argument("--ripple", action="store_true")
    d = cls.add_parser("duplicate", help="复制片段"); d.add_argument("--id", required=True)
    st = cls.add_parser("set", help="设片段参数"); st.add_argument("--id", required=True)
    for k in ("speed","volume","opacity","brightness","contrast","saturation","hue"):
        st.add_argument(f"--{k}", type=finite_float)
    for k, zh in (("reverse", "倒放（超30秒拒绝）"), ("flip-h", "水平镜像"), ("flip-v", "垂直镜像")):
        dest = k.replace("-", "_")
        st.add_argument(f"--{k}", dest=dest, action="store_true", default=None, help=zh)
        st.add_argument(f"--no-{k}", dest=dest, action="store_false",
                        help=f"取消{zh.split('（')[0]}")
    st.add_argument("--rotate", type=int, choices=[0, 90, 180, 270], help="旋转度数（顺时针）")
    st.add_argument("--speed-curve", dest="speed_curve",
                    help="曲线变速 0:1,0.5:2,1:0.5（归一时间:倍速，与倒放互斥）")
    st.add_argument("--no-speed-curve", dest="no_speed_curve", action="store_true",
                    help="清除速度曲线")
    st.add_argument("--mask", help="蒙版 rect:0.1,0.1,0.8,0.8,feather=0.05[,invert]（circle/linear 同式）")
    st.add_argument("--no-mask", dest="no_mask", action="store_true", help="清除蒙版")
    st.add_argument("--chroma", help="色键抠像 00ff00:0.3:0.1（颜色:similarity:blend）")
    st.add_argument("--no-chroma", dest="no_chroma", action="store_true", help="清除色键")
    ba = cls.add_parser("batch", help="多选批量操作（一个撤销步，失败整体回滚）")
    ba.add_argument("--ids", required=True, help="片段 id 逗号分隔，如 a,b,c")
    ba.add_argument("--op", required=True,
                    choices=["delete", "ripple-delete", "duplicate", "mute",
                             "unmute", "speed", "move", "volume", "opacity"])
    ba.add_argument("--speed", type=finite_float, help="batch speed 的倍速")
    ba.add_argument("--delta", type=finite_float, help="batch move 的整体平移秒数（可负）")
    ba.add_argument("--offset", type=finite_float, help="batch duplicate 的整体偏移秒数")
    ba.add_argument("--volume", type=finite_float)
    ba.add_argument("--opacity", type=finite_float)
    sa = cls.add_parser("split-audio", help="分离音频到空闲 A 轨（原片段静音，一次撤销步）")
    sa.add_argument("--id", required=True)
    fz = cls.add_parser("freeze", help="定格：抽帧成图上轨（默认3秒）"); fz.add_argument("--id", required=True)
    fz.add_argument("--at", type=finite_float, help="时间线秒（须在片段内，缺省片段起点）")
    fz.add_argument("--duration", type=finite_float, default=3.0); fz.add_argument("--track")
    tf = cls.add_parser("transform", help="设片段变换（位置/缩放/裁剪，PiP）"); tf.add_argument("--id", required=True)
    tf.add_argument("--x", type=finite_float); tf.add_argument("--y", type=finite_float)
    tf.add_argument("--scale", type=finite_float); tf.add_argument("--crop", type=finite_float)
    kf = cls.add_parser("keyframe", help="关键帧"); kfs = kf.add_subparsers(dest="ksub", required=True)
    ks = kfs.add_parser("set", help="加/改关键帧"); ks.add_argument("--id", required=True)
    ks.add_argument("--channel", required=True, choices=list(KF_CHANNELS))
    ks.add_argument("--at", type=finite_float, required=True); ks.add_argument("--value", type=finite_float, required=True)
    ks.add_argument("--ease", default="linear", choices=list(KF_EASES))
    kr = kfs.add_parser("remove", help="删关键帧"); kr.add_argument("--id", required=True)
    kr.add_argument("--channel", required=True); kr.add_argument("--at", type=finite_float, required=True)
    ac = cls.add_parser("autocut", help="静音检测自动粗剪（自建）"); ac.add_argument("--id", required=True)
    ac.add_argument("--threshold-db", type=finite_float, default=-40.0); ac.add_argument("--min-silence", type=finite_float, default=0.4)
    ac.add_argument("--margin", type=finite_float, default=0.1)
    cls.add_parser("list", help="片段列表")
    cp = cls.add_parser("compound", help="复合片段：选中多片段（可跨轨）打包成一个")
    cp.add_argument("--ids", required=True, help="片段 id 逗号分隔，如 a,b,c")
    cp.add_argument("--name", help="复合片段名")
    uc = cls.add_parser("uncompound", help="解组复合片段（内部片段映射回原轨道）")
    uc.add_argument("--id", required=True)

    tk = sub.add_parser("track", help="轨道"); tks = tk.add_subparsers(dest="sub", required=True)
    ts = tks.add_parser("set", help="设轨道参数"); ts.add_argument("--id", required=True); ts.add_argument("--volume", type=finite_float, required=True)
    tks.add_parser("list", help="轨道列表")
    ta = tks.add_parser("add", help="添加视频/音频轨"); ta.add_argument("--kind", required=True, choices=["video", "audio"])
    trm = tks.add_parser("remove", help="删除空轨（标题/字幕轨与末条同类轨不可删）"); trm.add_argument("--id", required=True)
    tcg = tks.add_parser("close-gaps", help="闭合本轨空隙（保转场重叠几何）"); tcg.add_argument("--id", required=True)

    tr = sub.add_parser("transition", help="转场"); trs = tr.add_subparsers(dest="sub", required=True)
    a = trs.add_parser("add", help="加转场"); a.add_argument("--a", required=True); a.add_argument("--b", required=True)
    a.add_argument("--duration", type=finite_float, default=1.0)
    a.add_argument("--type", default="cross_dissolve", choices=list(TRANSITION_TYPES))
    trs.add_parser("list", help="转场类型库")
    trr = trs.add_parser("remove", help="删除转场并恢复几何（--id 可填转场 id 或左片段 id）")
    trr.add_argument("--id", required=True)

    mk = sub.add_parser("marker", help="标记点（卡点）"); mks = mk.add_subparsers(dest="sub", required=True)
    ma = mks.add_parser("add", help="在时间线秒打标记（同帧更新 label）")
    ma.add_argument("--at", type=finite_float, required=True); ma.add_argument("--label", default="")
    mrm = mks.add_parser("remove", help="删标记（--at 秒或 --frame 帧号）")
    mrm.add_argument("--at", type=finite_float); mrm.add_argument("--frame", type=int)
    mks.add_parser("list", help="标记点列表")

    ti = sub.add_parser("title", help="标题"); tis = ti.add_subparsers(dest="sub", required=True)
    a = tis.add_parser("add", help="加标题文字"); a.add_argument("--text", required=True)
    a.add_argument("--start", type=finite_float, default=0); a.add_argument("--duration", type=finite_float, default=3)
    a.add_argument("--fontsize", type=int, default=48); a.add_argument("--color", default="white")
    tp = tis.add_parser("preset", help="花字预设：给现有标题换样式（--id）或新建（--text）")
    tp.add_argument("--name", required=True, help="预设名（title presets 查看）")
    tp.add_argument("--id", help="现有标题片段 id")
    tp.add_argument("--text", help="新建标题文字")
    tp.add_argument("--start", type=finite_float, default=0)
    tp.add_argument("--duration", type=finite_float, default=3)
    tp.add_argument("--anim", choices=["fade", "rise", "zoom", "typewriter",
                                       "reveal", "none"], help="覆盖入场动画")
    tp.add_argument("--fontsize", type=int); tp.add_argument("--color")
    tis.add_parser("presets", help="花字预设列表")

    sb = sub.add_parser("subtitle", help="字幕"); sbs = sb.add_subparsers(dest="sub", required=True)
    a = sbs.add_parser("add", help="加一条字幕"); a.add_argument("--text", required=True)
    a.add_argument("--start", type=finite_float, default=0); a.add_argument("--duration", type=finite_float, default=2)
    a.add_argument("--fontsize", type=int, default=28)
    im = sbs.add_parser("import", help="导入 SRT/ASS 字幕文件"); im.add_argument("file"); im.add_argument("--fontsize", type=int, default=28)
    exs = sbs.add_parser("export-srt", help="导出 sidecar SRT"); exs.add_argument("--out", required=True)
    exs.add_argument("--speaker-labels", action="store_true",
                     help="带 [SPEAKER_00] 说话人标记导出（借鉴 OpenASR --diarize 形状）")
    sbs.add_parser("list", help="字幕列表")
    sed = sbs.add_parser("edit", help="增量改一句字幕（只动那一句，回执报改动）")
    sed.add_argument("--id", help="字幕片段 id（与 --index 二选一）")
    sed.add_argument("--index", type=int, help="字幕编号 1 起（subtitle list 顺序）")
    sed.add_argument("--text", help="新文字")
    sed.add_argument("--start", type=finite_float, help="新起始秒")
    sed.add_argument("--duration", type=finite_float, help="新时长秒")
    sed.add_argument("--fontsize", type=int, help="新字号")
    sed.add_argument("--revision", type=int,
                     help="期望工程 revision（人机同改防撞：不符拒绝）")
    spc = sbs.add_parser("speaker-colors", help="智能字幕按说话人（ASR 溯源分组）着色")
    spc.add_argument("--palette", help="色板逗号分隔，如 #FFFFFF,#FFD166（缺省内置 8 色）")

    mc = sub.add_parser("multicam", help="多机位（2-4 路同拍，波形对齐/手动偏移）")
    mcs = mc.add_subparsers(dest="sub", required=True)
    mcc = mcs.add_parser("create", help="建多机位组（缺省音频波形互相关对齐）")
    mcc.add_argument("--media", required=True, help="媒体 id 逗号分隔，如 a,b,c（2-4 路）")
    mcc.add_argument("--offsets", help="手动偏移秒逗号分隔，如 0,1.2（给了就不自动对齐）")
    mcc.add_argument("--name", help="组名")
    mcs.add_parser("list", help="多机位组列表（偏移/切点读数）")
    mcut = mcs.add_parser("cut", help="加切机位点（机位号 1 起）")
    mcut.add_argument("--at", type=finite_float, required=True)
    mcut.add_argument("--angle", type=int, required=True)
    mcut.add_argument("--id", help="多机位组 id（缺省最新组）")
    mapp = mcs.add_parser("apply", help="按切点生成主轨片段序列")
    mapp.add_argument("--id", help="多机位组 id（缺省最新组）")
    mapp.add_argument("--track", default="V1")
    mapp.add_argument("--start", type=finite_float, default=0)
    mapp.add_argument("--replace", action="store_true", help="先删本组上次生成的片段再铺")
    mapp.add_argument("--audio-angle", type=int,
                      help="只有该机位出声（缺省声音跟画面走）")

    tpl = sub.add_parser("template", help="工程模板（内置 6 套自制+自存）")
    tpls = tpl.add_subparsers(dest="sub", required=True)
    tll = tpls.add_parser("list", help="模板列表（含占位槽说明）")
    tll.add_argument("--dir", help="用户模板目录（缺省 ~/.canvaspr/templates）")
    tla = tpls.add_parser("apply", help="按模板生成新工程（不覆盖现有文件）")
    tla.add_argument("--name", required=True)
    tla.add_argument("--out", required=True, help="新工程 JSON 路径")
    tla.add_argument("--dir", help="用户模板目录")
    tla.add_argument("--project-name", help="新工程名（缺省用模板名）")
    tls = tpls.add_parser("save", help="把当前工程存为模板（去媒体路径留结构）")
    tls.add_argument("--name", required=True)
    tls.add_argument("--dir", help="用户模板目录")
    tls.add_argument("--overwrite", action="store_true")
    tls.add_argument("--desc", default="")

    stk = sub.add_parser("sticker", help="自绘贴纸库（程序化绘制 PNG）")
    stks = stk.add_subparsers(dest="sub", required=True)
    stks.add_parser("list", help="贴纸列表")
    sta = stks.add_parser("add", help="贴纸上轨（带入场动画）")
    sta.add_argument("--name", required=True)
    sta.add_argument("--start", type=finite_float, default=0)
    sta.add_argument("--duration", type=finite_float, default=3)
    sta.add_argument("--track", help="视频轨（缺省找空闲轨/新建置顶轨）")
    sta.add_argument("--color", help="#RRGGBB（缺省贴纸默认色）")
    sta.add_argument("--scale", type=finite_float, default=0.3)
    sta.add_argument("--x", type=finite_float); sta.add_argument("--y", type=finite_float)
    sta.add_argument("--anim", default="pop",
                     choices=["pop", "fade", "slide", "none"])

    ef = sub.add_parser("effect", help="片段特效预设")
    efs = ef.add_subparsers(dest="sub", required=True)
    efs.add_parser("list", help="特效列表")
    efa = efs.add_parser("apply", help="给片段加特效（name=none 清除）")
    efa.add_argument("--id", required=True)
    efa.add_argument("--name", required=True,
                     help="shake/flash/vignette/blur_in/zoom_punch/none")
    efa.add_argument("--amount", type=finite_float, help="强度 0~1")
    efa.add_argument("--duration", type=finite_float, help="入场时长秒")

    # --- asr: 本地语音识别字幕（whisper.cpp，不上传） ---
    asr_ = sub.add_parser("asr", help="本地语音识别字幕（whisper.cpp 本机识别，不上传）")
    asrs = asr_.add_subparsers(dest="sub", required=True)
    asrs.add_parser("status", help="ASR 状态：探测识别程序/模型、未就绪中文引导")
    adm = asrs.add_parser("download-model", help="一键下载识别模型到数据目录（断点续传+sha256 校验，进度打 stderr）")
    adm.add_argument("--model", default="small-q5_1",
                     choices=["small-q5_1", "base-q5_1", "tiny-q5_1", "small"],
                     help="模型规格（默认 small-q5_1 约181MB 简体准；base-q5_1 约57MB 可能繁体）")
    asrs.add_parser("download-binary", help="一键下载 whisper.cpp 官方预编译识别程序（约9MB，进度打 stderr）")
    atr = asrs.add_parser("transcribe", help="识别生成字幕：--media 文件只出分段；--clip/--media-id 配合 --apply 落字幕轨")
    atr.add_argument("--media", help="媒体文件路径（只识别出分段，不落轨）")
    atr.add_argument("--clip", help="工程内片段 id（识别其口播，时间映射到时间线）")
    atr.add_argument("--media-id", help="工程媒体池 id（识别整段媒体，字幕从 0 秒落轨）")
    atr.add_argument("--project", dest="asr_project", help="工程 JSON 路径（也可放子命令前）")
    atr.add_argument("--apply", action="store_true", help="把识别字幕写进工程字幕轨并保存（缺省只预览）")
    atr.add_argument("--replace", action="store_true", help="落轨前删掉目标范围内旧的 ASR 字幕（手写字幕不动）")
    atr.add_argument("--language", default="zh", help="语言代码（zh 中文/en 英文/auto 自动）")
    atr.add_argument("--fontsize", type=int, default=28)
    atr.add_argument("--timeout", type=finite_float, help="识别超时秒数（缺省按时长自动）")
    atr.add_argument("--threads", type=int, help="识别线程数（缺省按 CPU 核数）")
    atr.add_argument("--diarize", action="store_true",
                     help="说话人分离标记（走本机 OpenASR 后端，没装中文报错不假装）")
    aal = asrs.add_parser("align", help="口播稿对轴：现成稿子对齐音频生成字幕时间轴（借鉴 OpenASR align）")
    aal.add_argument("--script-file", help="口播稿文本文件（UTF-8，一行一句或整段）")
    aal.add_argument("--script-text", help="口播稿文字（直接传）")
    aal.add_argument("--clip", help="工程内片段 id")
    aal.add_argument("--media-id", help="工程媒体池 id")
    aal.add_argument("--project", dest="asr_project", help="工程 JSON 路径（也可放子命令前）")
    aal.add_argument("--apply", action="store_true", help="把对轴字幕写进工程字幕轨并保存（缺省只预览）")
    aal.add_argument("--replace", action="store_true", help="落轨前删掉目标范围内旧的 ASR 字幕")
    aal.add_argument("--language", default="zh")
    aal.add_argument("--fontsize", type=int, default=28)
    aal.add_argument("--backend", default="auto", choices=["auto", "builtin", "openasr"],
                     help="auto=装了 OpenASR 先走其强制对齐、失败回退内置；builtin=whisper+文本对齐")
    aal.add_argument("--timeout", type=finite_float)
    aal.add_argument("--threads", type=int)
    acu = asrs.add_parser("cut", help="改文字稿剪视频：删掉某几句字幕=剪掉对应口播并波纹拼接（一次撤销）")
    acu.add_argument("--project", dest="asr_project", help="工程 JSON 路径（也可放子命令前）")
    acu.add_argument("--delete-segments", help="要删的字幕编号，逗号分隔，如 1,3,5（编号见 subtitle list 顺序）")
    acu.add_argument("--delete-text", action="append", default=[],
                     help="按字幕文字删除（含该文字的条目全删，可重复）")
    acu.add_argument("--pad", type=finite_float, default=0,
                     help="每段两端外扩秒数（吃掉句间气口）")
    acu.add_argument("--no-ripple", action="store_true",
                     help="只挖空不波纹拼接（保留空隙）")

    # --- smart: 智能媒体（抠像/人声分离/TTS 配音，全本地不上传） ---
    sm_ = sub.add_parser("smart", help="智能媒体：智能抠像/人声分离/TTS 配音（全本地，不上传）")
    sms = sm_.add_subparsers(dest="sub", required=True)
    sms.add_parser("status", help="智能媒体状态：三能力探测、未就绪中文引导与下载大小")
    smd = sms.add_parser("download", help="一键下载运行时/模型/配音程序到数据目录（断点续传+sha256 校验，进度打 stderr）")
    smd.add_argument("--what", default="all",
                     choices=["all", "runtime", "cutout", "separate", "tts", "piper"],
                     help="all=全部约200MB；runtime=推理运行时约29MB；cutout=抠像模型约25MB；separate=分离模型约64MB；tts=中文语音约60MB；piper=配音程序约22MB")
    smd.add_argument("--model", default="modnet",
                     choices=["modnet", "modnet-quantized"],
                     help="抠像模型规格（默认 modnet fp32 约25MB；量化版约6MB 边缘略软）")
    smc = sms.add_parser("cutout", help="智能抠像：图片->带 alpha PNG；视频->带 alpha WebM/MOV（逐帧）")
    smc.add_argument("--media", required=True, help="图片或视频文件路径")
    smc.add_argument("--out", help="输出路径（图片 .png / 视频 .webm|.mov；缺省原名加 _cutout）")
    smc.add_argument("--model", default="modnet",
                     choices=["modnet", "modnet-quantized"])
    smc.add_argument("--max-side", type=int, default=512,
                     help="推理参考边长（默认512；调大边缘更细但更慢）")
    smc.add_argument("--max-frames", type=int, default=900,
                     help="视频帧数护栏（默认900，约30秒@30fps）")
    smc.add_argument("--out-max-side", type=int, default=1920,
                     help="视频输出长边上限（默认1920，超过等比缩小）")
    smc.add_argument("--fps", type=finite_float,
                     help="视频输出帧率（降帧省时，如 15）")
    smc.add_argument("--timeout", type=finite_float, help="视频抠像超时秒数")
    smv = sms.add_parser("separate", help="人声分离：媒体->人声/伴奏两轨 wav（44100 立体声）")
    smv.add_argument("--media", required=True, help="带音轨的视频/音频文件路径")
    smv.add_argument("--out-dir", help="输出目录（缺省与源文件同目录，文件名加 _vocals/_accompaniment）")
    smv.add_argument("--overlap", type=finite_float, default=0.25,
                     help="分块重叠比例 0~0.75（默认0.25；越大接缝越平滑越慢）")
    smv.add_argument("--max-seconds", type=finite_float, default=1200,
                     help="时长护栏秒（默认1200）")
    smv.add_argument("--timeout", type=finite_float, help="分离超时秒数")
    smt = sms.add_parser("tts", help="TTS 配音：中文文案->wav（Piper 本机合成，多音字/数字读法不保证）")
    smt.add_argument("--text", required=True, help="要朗读的文案（≤2000字）")
    smt.add_argument("--out", required=True, help="输出 wav 路径")
    smt.add_argument("--voice", default="zh_CN-huayan-medium",
                     choices=["zh_CN-huayan-medium"],
                     help="语音（默认中文女声 huayan）")
    smt.add_argument("--speed", type=finite_float, default=1.0,
                     help="语速倍率 0.5~2.0（默认1.0，>1 更快）")
    smt.add_argument("--timeout", type=finite_float, help="合成超时秒数")

    pa = sub.add_parser("patch", help="patch ops 批量编辑"); pas = pa.add_subparsers(dest="sub", required=True)
    ap_ = pas.add_parser("apply", help="应用 ops JSON 数组（一次撤销步）")
    ap_.add_argument("--file", required=True); ap_.add_argument("--revision", type=int)

    fr = sub.add_parser("frame", help="渲染时间线单帧（给 agent 看画面）")
    fr.add_argument("--at", type=finite_float, required=True); fr.add_argument("--out", required=True)

    ex = sub.add_parser("export", help="真导出 MP4（ffmpeg filter_complex 渲染，进度打 stderr）")
    ex.add_argument("--out", required=True); ex.add_argument("--crf", type=int, default=20)
    ex.add_argument("--width", type=int, help="导出宽度（等比 pad 不拉伸，只给一边按工程比例补）")
    ex.add_argument("--height", type=int, help="导出高度（如竖屏 --width 1080 --height 1920）")
    ex.add_argument("--fps", type=finite_float, help="导出帧率（重采样，如 60）")
    ex.add_argument("--codec", default="h264", choices=["h264", "h265"], help="编码（h265=libx265）")
    ex.add_argument("--from", dest="range_start", type=finite_float,
                    help="区域导出起始秒（只导出该区间）")
    ex.add_argument("--to", dest="range_end", type=finite_float,
                    help="区域导出结束秒")
    ex.add_argument("--preset", default="veryfast",
                    choices=["ultrafast", "superfast", "veryfast", "faster", "fast",
                             "medium", "slow", "slower", "veryslow"])

    sub.add_parser("undo", help="撤销"); sub.add_parser("redo", help="重做")
    se = sub.add_parser("session", help="会话/工程文件状态"); ses = se.add_subparsers(dest="sub", required=True)
    ses.add_parser("show", help="查看当前会话工程")
    ss = ses.add_parser("set", help="设默认工程"); ss.add_argument("--project", required=True)
    return ap

def list_commands(parser=None, prefix=""):
    """Walk the argparse tree -> [{command, help}] for discovery.
    Pure parser introspection: no engine import, no probing."""
    parser = parser or build_parser()
    out = []
    for action in parser._actions:
        choices = getattr(action, "choices", None)
        if not isinstance(choices, dict):
            continue
        helps = {a.dest: a.help for a in getattr(action, "_choices_actions", [])}
        for name, sub_parser in choices.items():
            path = f"{prefix} {name}".strip()
            out.append({"command": path, "help": helps.get(name) or ""})
            out.extend(list_commands(sub_parser, path))
    return out

def _preprocess_argv(argv):
    """Accept --json anywhere (agents naturally append it last):
    strip standalone --json / --json=true tokens after the global
    position. A --json that is clearly an option value (previous
    token is a flag and it is not last / not followed by a flag)
    is left alone. Tokens after `--` are never touched."""
    out, json_mode = [], False
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            out.extend(argv[i:])
            break
        if tok == "--json" or tok.startswith("--json="):
            if tok.startswith("--json="):
                val = tok.split("=", 1)[1].lower()
                if val not in ("true", "1", "yes"):
                    out.append(tok)  # let argparse report it
                    i += 1
                    continue
            prev = out[-1] if out else None
            # --json right after a value-taking option is its value
            # (e.g. --topic --json); after a boolean flag it is ours.
            _VALUE_OPTS = {
                "--topic", "--text", "--name", "--model", "--endpoint",
                "--cloud-endpoint", "--cloud-model", "--cloud-key",
                "--out", "--out-dir", "--file", "--id", "--media",
                "--media-id", "--clip", "--project", "--script-file",
                "--script-text", "--label", "--color", "--palette",
                "--delete-text", "--delete-segments", "--ids", "--op", "--args",
                "--type", "--kind", "--what", "--voice", "--dir",
                "--ratio", "--channel", "--ease", "--anim", "--track",
                "--a", "--b", "--group-id", "--offsets", "--desc",
                "--speed-curve", "--mask", "--chroma", "--language",
                "--backend", "--crop", "--revision", "--at", "--start",
                "--duration", "--speed", "--volume", "--opacity"}
            is_value = prev in _VALUE_OPTS
            if is_value:
                out.append(tok)
            else:
                json_mode = True
            i += 1
            continue
        out.append(tok)
        i += 1
    return out, json_mode

def main():
    global _JSON_MODE
    argv, trailing_json = _preprocess_argv(sys.argv[1:])
    _JSON_MODE = trailing_json or _scan_json_mode(argv)
    # --version anywhere before `--`: answer without loading the engine.
    head = argv[:argv.index("--")] if "--" in argv else argv
    if "--version" in head or "-V" in head:
        if _JSON_MODE:
            print(json.dumps({"ok": True, "app": "DayCut·烛龙",
                              "version": VERSION}, ensure_ascii=False))
        else:
            print(f"DayCut·烛龙 v{VERSION}")
        return
    args = build_parser().parse_args(argv)
    J = args.json or trailing_json
    if args.cmd == "commands":  # discovery: no engine, no probing
        cmds = list_commands()
        emit({"version": VERSION, "commands": cmds,
              "count": len(cmds)}, J,
             "\n".join(f"{c['command']}\t{c['help']}" for c in cmds))
        return
    if args.cmd == "skill":  # 手册安装不依赖引擎/探活，秒回
        try:
            if args.sub == "install":
                r = install_skill(args.dir, link=args.link, force=args.force)
                emit({"skill_install": r}, J,
                     "手册已装：" + "、".join(x["dir"] for x in r["installed"]))
            else:
                emit({"skill_status": skill_status(args.dir)}, J)
        except Exception as e:
            fail(e, J)
        return
    try:
        _load_backend()
    except Exception as e:
        fail(e, J)
    try:
        if args.cmd == "info":
            # B-07: tool versions and Ollama probe in parallel, probe
            # short-timeout; serial stacking was the fixed ~9s under load.
            import concurrent.futures
            cfg, _ = ai_mod.load_config()
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                f_tools = ex.submit(engine.tool_status)
                f_ai = ex.submit(ai_mod.probe, cfg)
                tools, ai_status = f_tools.result(), f_ai.result()
            emit({"app": "DayCut·烛龙", "version": VERSION, "legacy_app": "CanvasPR", "engine": engine.VERSION, "tools": tools,
                  "font": engine.find_font(), "ai": ai_status}, J,
                 f"DayCut·烛龙 v{VERSION} (engine {engine.VERSION})\n{tools['ffmpeg_version']}\n"
                 f"ffprobe: {tools['ffprobe_version']}\nfont: {engine.find_font()}")
        elif args.cmd == "tools":
            emit({"tools": engine.tool_status()}, J)
        elif args.cmd == "insight":
            if args.sub == "list":
                emit({"insights": sorted(engine.INSIGHTS),
                      "count": len(engine.INSIGHTS)}, J)
            else:
                fn = engine.INSIGHTS.get(args.name)
                if fn is None:
                    fail(f"未知洞察能力 {args.name}，先跑 insight list", J)
                try:
                    kw = json.loads(args.args or "{}")
                    if not isinstance(kw, dict):
                        raise ValueError("--args 须为 JSON 对象")
                except Exception as e:
                    fail(f"--args 解析失败：{e}", J)
                try:
                    _, proj = load(args)
                except Exception:
                    proj = engine.new_project("洞察临时工程", 1280, 720, 30)
                emit({"insight": args.name, "result": fn(proj, **kw)}, J)
        elif args.cmd == "innovate":
            if args.sub == "list":
                emit({"count": len(engine.INNOVATIONS),
                      "innovations": engine.INNOVATION_META}, J)
            else:
                fn = engine.INNOVATIONS.get(args.name)
                if fn is None:
                    fail(f"未知创新 {args.name}，先跑 innovate list", J)
                try:
                    kw = json.loads(args.args or "{}")
                    if not isinstance(kw, dict):
                        raise ValueError("--args 须为 JSON 对象")
                except Exception as e:
                    fail(f"--args 解析失败：{e}", J)
                try:
                    _, proj = load(args)
                except Exception:
                    proj = engine.new_project("百新临时工程", 1280, 720, 30)
                emit({"innovation": args.name, "result": fn(proj, **kw)}, J)
        elif args.cmd == "ai":
            if args.sub == "status":
                cfg, _ = ai_mod.load_config()
                emit({"ai": ai_mod.probe(cfg), "settings": ai_mod.public_config(cfg),
                      "config_error": cfg.get("_config_error"),
                      "pull": ai_mod.pull_status()}, J)
            elif args.sub == "generate":
                proj = None
                try:
                    _, proj = load(args)
                except Exception:
                    proj = None
                emit({"ai": ai_mod.generate(args.kind, args.topic, proj)}, J)
            elif args.sub == "settings":
                patch = {}
                if args.enabled is not None: patch["enabled"] = bool(args.enabled)
                if args.auto_probe is not None: patch["auto_probe"] = bool(args.auto_probe)
                if args.auto_select is not None: patch["auto_select"] = bool(args.auto_select)
                if args.endpoint: patch["endpoint"] = args.endpoint
                if args.model is not None: patch["model"] = args.model
                cloud = {}
                if args.cloud_enabled is not None: cloud["enabled"] = bool(args.cloud_enabled)
                if args.cloud_endpoint: cloud["endpoint"] = args.cloud_endpoint
                if args.cloud_model: cloud["model"] = args.cloud_model
                if args.cloud_key: cloud["api_key"] = args.cloud_key
                if cloud: patch["cloud"] = cloud
                cfg = ai_mod.update_settings(patch)
                emit({"ai": ai_mod.probe(cfg), "settings": ai_mod.public_config(cfg)}, J)
            elif args.sub == "pull":
                # Synchronous: this process exits right after, so a
                # background thread would die before Ollama even sees
                # the request while we reported running=true.
                last = [None]
                def pull_prog(st):
                    if st["status"] == last[0]:
                        return
                    last[0] = st["status"]
                    print(json.dumps({"pull_status": st["status"],
                                      "model": st["model"]}, ensure_ascii=False)
                          if J else f"拉取模型 {st['model']}：{st['status']}",
                          file=sys.stderr, flush=True)
                emit({"pull": ai_mod.pull_sync(args.model, timeout=args.timeout,
                                               progress_cb=pull_prog)}, J)
        elif args.cmd == "probe":
            emit(engine.probe_media(args.file), J)
        elif args.cmd == "session":
            if args.sub == "set":
                write_session(args.project)
                emit({"project": os.path.abspath(args.project)}, J)
            else:
                if os.path.exists(SESSION_FILE):
                    try:
                        with open(SESSION_FILE, encoding="utf-8") as f:
                            cur = json.load(f)
                    except Exception:
                        raise ValueError(
                            f"会话文件损坏：{SESSION_FILE}，请重新 "
                            "session set --project <path>")
                else:
                    cur = {}
                emit({"session": cur}, J)
        elif args.cmd == "project" and args.sub == "new":
            if os.path.exists(args.out):
                raise ValueError(f"工程文件已存在，拒绝覆盖：{args.out}（换个文件名或先备份）")
            p = engine.new_project(args.name, args.width, args.height, args.fps, args.fps_num, args.fps_den)
            r = engine.save_project(p, args.out)
            write_session(args.out)
            emit({**r, "info": engine.project_info(p)}, J, f"已建工程 {r['saved']} ({r['bytes']} 字节)")
        elif args.cmd == "project" and args.sub == "set":
            path, p = load(args)
            if args.magnetic is None:
                raise ValueError("project set 须给 --magnetic 或 --no-magnetic")
            r = engine.set_magnetic(p, args.magnetic); save(path, p)
            emit(r, J, f"主轨磁吸={'开' if r['magnetic'] else '关'}（主轨 {r['main_track']}）")
        elif args.cmd == "canvas":
            path, p = load(args)
            if args.sub == "preset":
                r = engine.set_canvas(p, ratio=args.ratio)
            else:
                r = engine.set_canvas(p, width=args.width, height=args.height)
            save(path, p); emit({"canvas": r}, J,
                                f"画布 {r['from']} -> {r['width']}x{r['height']}")
        elif args.cmd == "project" and args.sub == "info":
            _, p = load(args); emit(engine.project_info(p), J)
        elif args.cmd == "project" and args.sub == "compact":
            _, p = load(args); emit({"compact": engine.compact_summary(p)}, J)
        elif args.cmd == "project" and args.sub == "export-mlt":
            _pp, p = load(args)
            if os.path.abspath(args.out) == os.path.abspath(_pp):
                raise ValueError("导出路径与工程文件相同，拒绝覆盖工程")
            emit(engine.export_mlt_xml(p, args.out), J)
        elif args.cmd == "media" and args.sub == "cut":
            emit(engine.cut_segment(args.file, args.start, args.end, args.out), J)
        elif args.cmd == "media":
            path, p = load(args)
            if args.sub == "add":
                m = engine.add_media(p, args.file); save(path, p); emit({"media": m}, J, f"已导入 {m['id']} {m['name']} {m['kind']} {m['duration']}s")
            elif args.sub == "waveform":
                emit({"waveform": engine.waveform(p, args.media, args.buckets)}, J)
            elif args.sub == "proxy":
                r = engine.make_proxy(p, args.media, args.height); save(path, p); emit({"proxy": r}, J)
            elif args.sub == "beats":
                r = engine.apply_beats(p, args.id, apply_markers=args.apply_markers)
                if args.apply_markers: save(path, p)
                emit({"beats": r}, J,
                     f"节拍 {len(r['beats_s'])} 个，BPM {r['bpm']}")
            elif args.sub == "remove":
                r = engine.remove_media(p, args.id); save(path, p); emit({"media": r}, J)
            else:
                emit({"media": p["media"]}, J)
        elif args.cmd == "clip":
            path, p = load(args)
            if args.sub == "add":
                c = engine.add_clip(p, args.media, args.track, args.start, args.in_point, args.out_point, args.speed, args.volume, args.opacity)
                save(path, p); emit({"clip": c}, J, f"已加片段 {c['id']} -> {c['track_id']} @{c['start']}s (f{c['start_f']})")
            elif args.sub == "trim":
                c = engine.trim_clip(p, args.id, args.in_point, args.out_point); save(path, p); emit({"clip": c}, J)
            elif args.sub == "split":
                r = engine.split_clip(p, args.id, args.at); save(path, p); emit(r, J, f"已分割: {r['left']['id']} + {r['right']['id']}")
            elif args.sub == "move":
                c = engine.move_clip(p, args.id, args.start, args.track); save(path, p); emit({"clip": c}, J)
            elif args.sub == "remove":
                r = engine.remove_clip(p, args.id, args.ripple); save(path, p); emit(r, J)
            elif args.sub == "duplicate":
                c = engine.duplicate_clip(p, args.id); save(path, p); emit({"clip": c}, J)
            elif args.sub == "set":
                kw = {k: getattr(args, k) for k in ("speed","volume","opacity","brightness","contrast","saturation","hue","reverse","flip_h","flip_v","rotate")}
                if args.speed_curve is not None:
                    kw["speed_curve"] = parse_speed_curve(args.speed_curve)
                elif args.no_speed_curve:
                    kw["speed_curve"] = False
                if args.mask is not None:
                    kw["mask"] = parse_mask(args.mask)
                elif args.no_mask:
                    kw["mask"] = False
                if args.chroma is not None:
                    kw["chroma"] = parse_chroma(args.chroma)
                elif args.no_chroma:
                    kw["chroma"] = False
                c = engine.set_clip(p, args.id, **kw); save(path, p); emit({"clip": c}, J)
            elif args.sub == "batch":
                ids = [x.strip() for x in args.ids.split(",") if x.strip()]
                params = {}
                if args.speed is not None: params["speed"] = args.speed
                if args.delta is not None: params["delta_s"] = args.delta
                if args.offset is not None: params["offset_s"] = args.offset
                if args.volume is not None: params["volume"] = args.volume
                if args.opacity is not None: params["opacity"] = args.opacity
                r = engine.batch_ops(p, ids, args.op, params)
                save(path, p); emit({"batch": r}, J,
                                    f"批量 {r['op']} 完成，影响 {r['affected']} 个片段")
            elif args.sub == "split-audio":
                r = engine.split_audio(p, args.id); save(path, p); emit({"split_audio": r}, J,
                    f"已分离音频 -> {r['track_id']} 新片段 {r['clip']['id']}，原片段已静音")
            elif args.sub == "freeze":
                r = engine.freeze_frame(p, args.id, args.at, args.duration, args.track)
                save(path, p); emit({"freeze": r}, J,
                    f"已定格 {r['at_s']}s -> {r['track_id']} 片段 {r['clip']['id']}（{r['duration_s']}s）图 {r['image']}")
            elif args.sub == "transform":
                c = engine.set_transform(p, args.id, args.x, args.y, args.scale, args.crop)
                save(path, p); emit({"clip": c}, J)
            elif args.sub == "keyframe":
                if args.ksub == "set":
                    c = engine.set_keyframe(p, args.id, args.channel, args.at, args.value, args.ease)
                else:
                    c = engine.remove_keyframe(p, args.id, args.channel, args.at)
                save(path, p); emit({"clip": c}, J)
            elif args.sub == "autocut":
                r = engine.autocut(p, args.id, args.threshold_db, args.min_silence, args.margin)
                save(path, p); emit({"autocut": r}, J)
            elif args.sub == "compound":
                ids = [x.strip() for x in args.ids.split(",") if x.strip()]
                r = engine.compound_clips(p, ids, name=args.name)
                save(path, p)
                emit({"compound": r}, J,
                     f"已打包复合片段 {r['clip']['id']} -> {r['track_id']} "
                     f"({r['inner_clips']} 个内部片段，{r['span_s']}s)")
            elif args.sub == "uncompound":
                r = engine.uncompound_clip(p, args.id); save(path, p)
                emit({"uncompound": r}, J,
                     f"已解组，还原 {len(r['restored'])} 个片段")
            elif args.sub == "list":
                emit({"clips": [{"track": t["id"], **c} for t in p["tracks"] for c in t["clips"]]}, J)
        elif args.cmd == "track":
            path, p = load(args)
            if args.sub == "set":
                r = engine.set_track_volume(p, args.id, args.volume); save(path, p); emit({"track": r}, J)
            elif args.sub == "add":
                r = engine.add_track(p, args.kind); save(path, p)
                emit({"track": {k: r[k] for k in ("id", "kind", "label", "volume")}}, J)
            elif args.sub == "remove":
                r = engine.remove_track(p, args.id); save(path, p); emit({"track": r}, J)
            elif args.sub == "close-gaps":
                r = engine.ripple_close_gaps(p, args.id); save(path, p); emit({"close_gaps": r}, J,
                    f"已闭合 {args.id} 空隙：移动 {r['moved_count']} 个片段，共 {r['closed_f']} 帧")
            else:
                emit({"tracks": engine.project_info(p)["tracks"]}, J)
        elif args.cmd == "transition":
            if args.sub == "list":
                emit({"types": list(engine.TRANSITION_TYPES.keys())}, J)
            elif args.sub == "remove":
                path, p = load(args); r = engine.remove_transition(p, args.id)
                save(path, p); emit({"transition": r}, J)
            else:
                path, p = load(args); tr = engine.add_transition(p, args.a, args.b, args.duration, args.type)
                save(path, p); emit({"transition": tr}, J)
        elif args.cmd == "marker":
            path, p = load(args)
            if args.sub == "add":
                r = engine.add_marker(p, args.at, args.label); save(path, p); emit(r, J)
            elif args.sub == "remove":
                r = engine.remove_marker(p, args.at, f=args.frame); save(path, p); emit(r, J)
            else:
                emit({"markers": engine.list_markers(p)}, J)
        elif args.cmd == "title":
            if args.sub == "presets":
                emit({"presets": engine.list_title_presets()}, J)
            elif args.sub == "preset":
                path, p = load(args)
                c = engine.apply_title_preset(
                    p, args.name, clip_id=args.id, text=args.text,
                    start=args.start, duration=args.duration, anim=args.anim,
                    fontsize=args.fontsize, color=args.color)
                save(path, p)
                emit({"title": c}, J, f"已用花字预设 {args.name}: {c['text']}")
            else:
                path, p = load(args); c = engine.add_title(p, args.text, args.start, args.duration, args.fontsize, args.color)
                save(path, p); emit({"title": c}, J, f"已加标题 {c['id']}: {c['text']}")
        elif args.cmd == "subtitle":
            path, p = load(args)
            if args.sub == "add":
                c = engine.add_subtitle(p, args.text, args.start, args.duration, args.fontsize)
                save(path, p); emit({"subtitle": c}, J)
            elif args.sub == "edit":
                if args.revision is not None and args.revision != int(
                        p.get("_loaded_revision") or p.get("revision") or 0):
                    raise engine.ConflictError(
                        f"工程已被改过（当前 revision "
                        f"{p.get('_loaded_revision')}，你基于 {args.revision}），"
                        "请重新 subtitle list 后再改这一句")
                r = engine.edit_subtitle(
                    p, clip_id=args.id, index=args.index, text=args.text,
                    start=args.start, duration=args.duration,
                    fontsize=args.fontsize)
                if not r["noop"]:
                    r["revision"] = save(path, p)["revision"]
                else:
                    r["revision"] = p.get("revision")
                emit({"subtitle_edit": r}, J,
                     f"第 {r['index']} 句已改（{', '.join(r['changed']) or '无变化'}），"
                     f"其余 {r['unchanged_clips']} 个片段未动，revision {r['revision']}")
            elif args.sub == "import":
                r = engine.import_subtitles(p, args.file, args.fontsize); save(path, p); emit({"import": r}, J)
            elif args.sub == "speaker-colors":
                palette = [x.strip() for x in args.palette.split(",")
                           if x.strip()] if args.palette else None
                r = engine.subtitle_speaker_colors(p, palette=palette)
                save(path, p)
                emit({"speaker_colors": r}, J,
                     f"已按说话人着色 {r['colored']} 条字幕")
            elif args.sub == "export-srt":
                if os.path.abspath(args.out) == os.path.abspath(path):
                    raise ValueError("导出路径与工程文件相同，拒绝覆盖工程")
                emit(engine.export_srt(p, args.out,
                                       speaker_labels=args.speaker_labels), J)
            else:
                t = next((x for x in p["tracks"] if x["kind"] == "subtitle"), {"clips": []})
                emit({"subtitles": t["clips"]}, J)
        elif args.cmd == "multicam":
            path, p = load(args)
            if args.sub == "create":
                media_ids = [x.strip() for x in args.media.split(",") if x.strip()]
                offsets = None
                if args.offsets:
                    try:
                        offsets = [finite_float(x) for x in args.offsets.split(",")
                                   if x.strip()]
                    except Exception:
                        raise ValueError(
                            f"--offsets 须为逗号分隔的秒数，如 0,1.2（收到 {args.offsets!r}）")
                r = engine.create_multicam(p, media_ids, offsets_s=offsets,
                                           name=args.name)
                save(path, p)
                emit({"multicam": r}, J,
                     f"已建多机位组 {r['group']['id']}，偏移 {r['offsets_s']}s，"
                     f"可用 {r['duration_s']}s")
            elif args.sub == "list":
                emit({"multicam": engine.list_multicam(p)}, J)
            elif args.sub == "align":
                if args.script_file:
                    with open(args.script_file, encoding="utf-8") as f:
                        script_text = f.read()
                elif args.script_text:
                    script_text = args.script_text
                else:
                    raise ValueError("请给口播稿：--script-file <稿子.txt> 或 --script-text <文字>")
                if not (args.clip or args.media_id):
                    raise ValueError("请指定 --clip <片段id> 或 --media-id <媒体id>")
                if args.asr_project: args.project = args.asr_project
                path, p = load(args)
                kw = {"progress_cb": asr_prog}
                if args.timeout: kw["timeout"] = args.timeout
                if args.threads: kw["threads"] = args.threads
                plan = asr.plan_align(p, script_text,
                                      media_id=args.media_id,
                                      clip_id=args.clip,
                                      language=args.language,
                                      backend=args.backend, **kw)
                if args.apply:
                    r = asr.apply_segments_to_project(
                        p, plan, fontsize=args.fontsize,
                        replace=args.replace)
                    save(path, p)
                    emit({"align": {**r, "applied": True,
                                    "backend": plan.get("backend"),
                                    "coverage": plan.get("coverage"),
                                    "warning": plan.get("warning")}}, J,
                         f"口播稿已对轴落轨 {r['added_count']} 条"
                         f"（后端 {plan.get('backend')}）")
                else:
                    emit({"align": {**plan, "applied": False,
                                    "hint": "加 --apply 把以上字幕写进工程字幕轨"}}, J,
                         "\n".join(f"{s['index']}. [{s['start']:.2f} --> {s['end']:.2f}] {s['text']}"
                                   for s in plan["segments"]))
            elif args.sub == "cut":
                r = engine.multicam_cut(p, args.at, args.angle, group_id=args.id)
                save(path, p)
                emit({"multicam_cut": r}, J,
                     f"切点已更新：{r['cuts']}")
            elif args.sub == "apply":
                r = engine.apply_multicam(p, group_id=args.id, track_id=args.track,
                                          start_s=args.start,
                                          replace=args.replace,
                                          audio_angle=args.audio_angle)
                save(path, p)
                emit({"multicam_apply": r}, J,
                     f"已铺 {len(r['clips'])} 个多机位片段到 {r['track_id']}")
        elif args.cmd == "template":
            if args.sub == "list":
                emit({"templates": engine.list_templates(args.dir)}, J)
            elif args.sub == "apply":
                if os.path.exists(args.out):
                    raise ValueError(f"工程文件已存在，拒绝覆盖：{args.out}（换个文件名）")
                assets = os.path.join(
                    os.path.dirname(os.path.abspath(args.out)),
                    ".canvaspr_templates")
                p = engine.apply_template(args.name, templates_dir=args.dir,
                                          assets_dir=assets,
                                          project_name=args.project_name)
                r = engine.save_project(p, args.out)
                write_session(args.out)
                emit({**r, "info": engine.project_info(p),
                      "template": p.get("template")}, J,
                     f"已按模板 {args.name} 生成工程 {r['saved']}")
            elif args.sub == "save":
                _pp, p = load(args)
                r = engine.save_template(p, args.name, templates_dir=args.dir,
                                         overwrite=args.overwrite,
                                         desc=args.desc)
                emit({"template": r}, J,
                     f"已存模板 {r['name']}（{r['slots']} 个占位槽）-> {r['path']}")
        elif args.cmd == "sticker":
            if args.sub == "list":
                emit({"stickers": engine.list_stickers()}, J)
            else:
                path, p = load(args)
                assets = os.path.join(
                    os.path.dirname(os.path.abspath(path)),
                    ".canvaspr_stickers")
                r = engine.add_sticker(
                    p, args.name, start=args.start, duration=args.duration,
                    track_id=args.track, color=args.color, scale=args.scale,
                    x=args.x, y=args.y, anim=args.anim, assets_dir=assets)
                save(path, p)
                emit({"sticker": r}, J,
                     f"贴纸 {args.name} 已上 {r['track_id']} 轨，图 {r['image']}")
        elif args.cmd == "effect":
            if args.sub == "list":
                emit({"effects": engine.list_effects()}, J)
            else:
                path, p = load(args)
                r = engine.apply_effect(p, args.id, args.name,
                                        amount=args.amount,
                                        duration_s=args.duration)
                save(path, p)
                emit({"effect": r}, J, f"特效 {args.name} 已加到片段 {args.id}")
        elif args.cmd == "asr":
            asr = _load_asr()
            def asr_prog(st):
                print(json.dumps({"asr_progress": st}, ensure_ascii=False)
                      if J else f"ASR 进度：{st}",
                      file=sys.stderr, flush=True)
            if args.sub == "status":
                st = asr.detect()
                emit({"asr": st, "ensure": asr.ensure_model()}, J,
                     st["message"])
            elif args.sub == "download-model":
                emit({"download": asr.download_model(
                    args.model, progress_cb=asr_prog)}, J)
            elif args.sub == "download-binary":
                emit({"download": asr.download_binary(
                    progress_cb=asr_prog)}, J)
            elif args.sub == "transcribe":
                kw = {"progress_cb": asr_prog}
                if args.timeout: kw["timeout"] = args.timeout
                if args.threads: kw["threads"] = args.threads
                if args.media:
                    if args.apply:
                        raise ValueError("--media 只识别出分段；落轨请用 --clip 或 --media-id 配合 --apply")
                    r = asr.transcribe_full(args.media, args.language, **kw)
                    segs = asr.normalize_segments(r["segments"])
                    emit({"transcribe": {"segments": [
                        {k: s[k] for k in ("start", "end", "text")}
                        for s in segs],
                        "raw_count": len(r["segments"]),
                        "language": r["language"], "model": r["model"],
                        "elapsed_s": r["elapsed_s"]}}, J,
                        "\n".join(f"[{s['start']:.2f} --> {s['end']:.2f}] {s['text']}"
                                  for s in segs))
                elif args.clip or args.media_id:
                    if args.asr_project: args.project = args.asr_project
                    path, p = load(args)
                    plan = asr.plan_transcribe(
                        p, media_id=args.media_id, clip_id=args.clip,
                        language=args.language, diarize=args.diarize, **kw)
                    if args.apply:
                        r = asr.apply_segments_to_project(
                            p, plan, fontsize=args.fontsize,
                            replace=args.replace)
                        save(path, p)
                        emit({"transcribe": {**r, "applied": True}}, J,
                             f"已落字幕轨 {r['added_count']} 条（模型 {r['model']}）")
                    else:
                        emit({"transcribe": {**plan, "applied": False,
                              "hint": "加 --apply 把以上字幕写进工程字幕轨"}}, J,
                             "\n".join(f"{s['index']}. [{s['start']:.2f} --> {s['end']:.2f}] {s['text']}"
                                       for s in plan["segments"]))
                else:
                    raise ValueError("请指定 --media <文件> 或 --clip <片段id> 或 --media-id <媒体id>")
            elif args.sub == "align":
                if args.script_file:
                    with open(args.script_file, encoding="utf-8") as f:
                        script_text = f.read()
                elif args.script_text:
                    script_text = args.script_text
                else:
                    raise ValueError("请给口播稿：--script-file <稿子.txt> 或 --script-text <文字>")
                if not (args.clip or args.media_id):
                    raise ValueError("请指定 --clip <片段id> 或 --media-id <媒体id>")
                if args.asr_project: args.project = args.asr_project
                path, p = load(args)
                kw = {"progress_cb": asr_prog}
                if args.timeout: kw["timeout"] = args.timeout
                if args.threads: kw["threads"] = args.threads
                plan = asr.plan_align(p, script_text,
                                      media_id=args.media_id,
                                      clip_id=args.clip,
                                      language=args.language,
                                      backend=args.backend, **kw)
                if args.apply:
                    r = asr.apply_segments_to_project(
                        p, plan, fontsize=args.fontsize,
                        replace=args.replace)
                    save(path, p)
                    emit({"align": {**r, "applied": True,
                                    "backend": plan.get("backend"),
                                    "coverage": plan.get("coverage"),
                                    "warning": plan.get("warning")}}, J,
                         f"口播稿已对轴落轨 {r['added_count']} 条"
                         f"（后端 {plan.get('backend')}）")
                else:
                    emit({"align": {**plan, "applied": False,
                                    "hint": "加 --apply 把以上字幕写进工程字幕轨"}}, J,
                         "\n".join(f"{s['index']}. [{s['start']:.2f} --> {s['end']:.2f}] {s['text']}"
                                   for s in plan["segments"]))
            elif args.sub == "cut":
                if args.asr_project: args.project = args.asr_project
                path, p = load(args)
                delete_segments = None
                if args.delete_segments:
                    try:
                        delete_segments = [int(x) for x in
                                           args.delete_segments.split(",")
                                           if x.strip()]
                    except ValueError:
                        raise ValueError(
                            f"--delete-segments 须为逗号分隔的字幕编号，如 1,3,5（收到 {args.delete_segments!r}）")
                r = asr.cut_by_transcript(
                    p, delete_segments=delete_segments,
                    delete_texts=args.delete_text or None,
                    pad=args.pad, ripple=not args.no_ripple)
                save(path, p)
                emit({"cut": r}, J,
                     f"已剪掉 {r['delete_seconds']}s 口播，工程时长 "
                     f"{r['duration_before_s']}s -> {r['duration_after_s']}s")
        elif args.cmd == "smart":
            smart = _load_smart()
            def smart_prog(st):
                print(json.dumps({"smart_progress": st}, ensure_ascii=False)
                      if J else f"智能媒体进度：{st}",
                      file=sys.stderr, flush=True)
            if args.sub == "status":
                st = smart.detect()
                emit({"smart": st}, J, st["message"])
            elif args.sub == "download":
                emit({"download": smart.download(
                    args.what, progress_cb=smart_prog,
                    cutout_model=args.model)}, J)
            elif args.sub == "cutout":
                info = engine.probe_media(args.media)
                if info.get("kind") == "image":
                    r = smart.cutout_image(
                        args.media, args.out, model=args.model,
                        max_side=args.max_side, progress_cb=smart_prog)
                    emit({"cutout": r}, J,
                         f"已抠像 {r['output']}（{r['width']}x{r['height']}，"
                         f"前景占比 {r['foreground_ratio']}）")
                elif info.get("has_video"):
                    r = smart.cutout_video(
                        args.media, args.out, model=args.model,
                        max_side=args.max_side, max_frames=args.max_frames,
                        out_max_side=args.out_max_side, fps=args.fps,
                        progress_cb=smart_prog, timeout=args.timeout)
                    emit({"cutout": r}, J,
                         f"已抠像视频 {r['output']}（{r['frames']} 帧，"
                         f"{r['codec']}）")
                else:
                    raise ValueError(f"素材不是图片或视频，无法抠像：{args.media}")
            elif args.sub == "separate":
                r = smart.separate_vocals(
                    args.media, out_dir=args.out_dir,
                    overlap=args.overlap, max_seconds=args.max_seconds,
                    progress_cb=smart_prog, timeout=args.timeout)
                emit({"separate": r}, J,
                     f"已分离：人声 {r['vocals']} / 伴奏 {r['accompaniment']}")
            elif args.sub == "tts":
                r = smart.tts(args.text, args.out, voice=args.voice,
                              speed=args.speed, progress_cb=smart_prog,
                              timeout=args.timeout)
                emit({"tts": r}, J,
                     f"已配音 {r['output']}（{r['duration_s']}s @ "
                     f"{r['sample_rate']}Hz）")
        elif args.cmd == "patch":
            path, p = load(args)
            with open(args.file, encoding="utf-8") as f:
                ops = _validate_patch_ops(
                    json.load(f, parse_constant=_reject_patch_constant))
            r = engine.apply_patch(p, ops, args.revision); save(path, p); emit({"patch": r}, J)
        elif args.cmd == "frame":
            _pp, p = load(args)
            if os.path.abspath(args.out) == os.path.abspath(_pp):
                raise ValueError("抽帧路径与工程文件相同，拒绝覆盖工程")
            emit(engine.render_frame(p, args.at, args.out), J)
        elif args.cmd == "export":
            _pp, p = load(args)
            if os.path.abspath(args.out) == os.path.abspath(_pp):
                raise ValueError("导出路径与工程文件相同，拒绝覆盖工程")
            def prog(pct):
                print(json.dumps({"progress": pct}) if J else f"export {pct}%", file=sys.stderr, flush=True)
            r = engine.export_mp4(p, args.out, crf=args.crf, preset=args.preset,
                                  progress_cb=prog, width=args.width,
                                  height=args.height, fps=args.fps, codec=args.codec,
                                  range_start=args.range_start,
                                  range_end=args.range_end)
            emit(r, J, f"已导出 {r['output']} {r['bytes']} 字节 {r['duration']}s {r['width']}x{r['height']} 回验={r['verify']['ok']}")
        elif args.cmd == "undo":
            path, p = load(args); r = engine.undo(p); save(path, p); emit(r, J)
        elif args.cmd == "redo":
            path, p = load(args); r = engine.redo(p); save(path, p); emit(r, J)
        else:
            fail(f"未知命令 {args.cmd}", J)
    except Exception as e:
        fail(e, J)

if __name__ == "__main__":
    try:
        main()
        sys.stdout.flush()
    except KeyboardInterrupt:
        if _JSON_MODE:
            print(json.dumps({"ok": False, "code": "interrupted",
                              "error": "操作已中断"}, ensure_ascii=False))
        else:
            print("错误：操作已中断", file=sys.stderr)
        sys.exit(130)
    except BrokenPipeError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
        except OSError:
            pass
        sys.exit(141)


def _version_selfcheck():
    """v1.1.9: CLI/engine version agreement probe for support reports."""
    import engine as _e
    return {"cli": VERSION, "engine": _e.VERSION,
            "agree": _e.VERSION == VERSION}
