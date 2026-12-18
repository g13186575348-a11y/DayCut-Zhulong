#!/usr/bin/env python3
"""DayCut·烛龙 v3.2.1 local server (stdlib only; legacy name CanvasPR).

v0.5 前端批次：草稿列表（数据目录 drafts/ 多工程文件）+ 自动保存 +
崩溃恢复提示、主轨磁吸/画布比例/多选批量/节拍检测路由、ASR 字幕
（/api/asr/status|download|transcribe|cut，异步任务同 export 模式）、
区域导出参数。草稿语义：当前打开的草稿即工作工程（STATE.project_path
指向 drafts/<id>.json）；旧单文件 project.json 首次启动只复制迁移为
草稿、原文件永不删除/改写，之后编辑只落草稿文件。显式 --project 或
/api/open 打开的外部工程不进草稿列表，切换草稿前会先保存它。

v0.6 前端批次：复合片段（打包/解组/子时间线内编辑）、多机位
（建组/切点增删/应用到主轨）、工程模板（画廊生成新草稿/存为模板）、
贴纸/特效/花字/说话人字幕着色、智能三件（/api/smart/status|download|
cutout|separate|tts，异步任务+轮询同 ASR 模式，结果自动入媒体池）。
模板/贴纸/智能产物都落数据目录（templates/、stickers/、smart-output/），
不写工程目录、不碰用户素材原文件。
"""
import argparse, atexit, copy, gzip, inspect, json, os, re, shutil, sys, threading, time, urllib.parse, uuid
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engine
import ai as ai_mod

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "3.2.1"
_STARTED_AT = time.time()
MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
# Bound concurrent connections: ThreadingHTTPServer otherwise spawns an
# unbounded thread per socket (slow-loris / burst exhaustion). Excess
# connections get an immediate 503 + Retry-After instead of queueing.
_CONN_SEM = threading.BoundedSemaphore(64)

class HttpError(Exception):
    """HTTP-layer error with a real status code (400/404/405/411/413/415…)."""
    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.code = code or {400: "bad_request", 403: "forbidden",
                             404: "not_found", 405: "method_not_allowed",
                             411: "length_required", 413: "too_large",
                             415: "unsupported_media_type",
                             503: "busy"}.get(status, "error")

def _job_snapshot(job):
    """Deep-copy a mutable job dict before serializing: worker threads
    update pct/result concurrently, and json.dumps over a live dict can
    raise 'dictionary changed size during iteration' mid-response."""
    return copy.deepcopy(job)
# Writable data dir (desktop shell sets DAYCUT_DATA to %LOCALAPPDATA%\DayCut;
# web edition defaults to the project root, as before).
DATA_DIR = os.environ.get("DAYCUT_DATA") or os.path.join(HERE, "..")
os.makedirs(DATA_DIR, exist_ok=True)
# ASR 模型/二进制与草稿共用同一数据目录（手动 CANVASPR_DATA_DIR 不覆盖）。
os.environ.setdefault("CANVASPR_DATA_DIR", os.path.abspath(DATA_DIR))
try:
    import asr as asr_mod
    ASR_IMPORT_ERROR = None
except Exception as _asr_exc:  # 旧包缺 asr.py 时界面给中文引导，不拖垮服务
    asr_mod = None
    ASR_IMPORT_ERROR = str(_asr_exc)
try:
    import smart as smart_mod
    SMART_IMPORT_ERROR = None
except Exception as _smart_exc:  # 旧包缺 smart.py 时智能三卡给中文引导
    smart_mod = None
    SMART_IMPORT_ERROR = str(_smart_exc)
# v0.6 Piper 随包桥接：Windows 包把官方 Piper 解到 bin/piper/（exe 与
# espeak-ng 数据/动态库同目录），smart 的随包探测只认 bin/ 直下文件，
# 故 server 启动时把随包 piper 显式指给 CANVASPR_PIPER_BIN（用户手动
# 设过该变量则不覆盖）。CLI 直跑 canvaspr.py 不经 server，仍需手动设
# 该变量或一键下载——挂账见交付回报。
if not os.environ.get("CANVASPR_PIPER_BIN"):
    for _piper_cand in (
            os.path.join(HERE, "..", "bin", "piper", "piper.exe"),
            os.path.join(HERE, "..", "bin", "piper", "piper"),
            os.path.join(HERE, "bin", "piper", "piper.exe"),
            os.path.join(HERE, "bin", "piper", "piper")):
        if os.path.isfile(_piper_cand):
            os.environ["CANVASPR_PIPER_BIN"] = os.path.abspath(_piper_cand)
            break
LEGACY_PROJECT_PATH = os.path.join(DATA_DIR, "project.json")
STATE = {"project_path": LEGACY_PROJECT_PATH, "project": None,
         "draft_id": None, "explicit_project": False,
         "dirty": False, "last_saved_at": None, "recovered": None,
         "session_started": False,
         "export": {"running": False, "pct": 0, "result": None, "error": None},
         "asr_download": {"running": False, "pct": 0, "result": None, "error": None},
         "asr_transcribe": {"running": False, "pct": 0, "stage": None,
                            "result": None, "error": None},
         "smart_download": {"running": False, "pct": 0, "what": None,
                            "label": None, "downloaded": 0, "total": None,
                            "result": None, "error": None},
         "smart_job": {"running": False, "pct": 0, "kind": None,
                       "stage": None, "label": None,
                       "result": None, "error": None}}
LOCK = threading.RLock()  # serialize project mutations (ThreadingHTTPServer)
_AUTOSAVE_TIMER = [None]

def public_project(p):
    """Project copy for API responses: strip undo snapshots (a 200-clip
    project otherwise ships ~12MB of history on every response)."""
    q = {k: v for k, v in p.items() if k not in ("_undo", "_redo")}
    q["undo_depth"] = len(p.get("_undo", [])); q["redo_depth"] = len(p.get("_redo", []))
    return q

def proj():
    if STATE["project"] is None:
        if os.path.isdir(STATE["project_path"]):
            raise ValueError(f"工程路径是目录，不是工程文件：{STATE['project_path']}，请用 --project 指定工程 JSON 文件")
        if not STATE["explicit_project"]:
            _drafts_init()  # 旧 project.json 复制迁移 / 选定当前草稿
        if os.path.exists(STATE["project_path"]):
            STATE["project"] = engine.load_project(STATE["project_path"])
        else:
            STATE["project"] = engine.new_project()
            engine.save_project(STATE["project"], STATE["project_path"])
        _session_begin()
    return STATE["project"]

def persist():
    r = engine.save_project(proj(), STATE["project_path"])
    STATE["dirty"] = False
    STATE["last_saved_at"] = time.time()
    _session_touch()
    return r

def _schedule_autosave():
    """自动保存防抖：每次编辑已同步落盘（persist），防抖定时器只兜底
    任何绕过 persist 的脏状态，1.2 秒无新编辑后补落一次。"""
    if _AUTOSAVE_TIMER[0] is not None:
        _AUTOSAVE_TIMER[0].cancel()
    def _run():
        with LOCK:
            if STATE["dirty"] and STATE["project"] is not None:
                try:
                    persist()
                except Exception:
                    pass  # 冲突等错误由下一次显式操作报给界面
    t = threading.Timer(1.2, _run)
    t.daemon = True
    _AUTOSAVE_TIMER[0] = t
    t.start()

# ---- v0.5 草稿管理 ---------------------------------------------------------
# 数据目录 drafts/<id>.json 多工程文件 + drafts/index.json（current/创建时间）。
# 当前打开的草稿即工作工程；切换/新建前先 persist 当前工程（自动保存）。
# 旧 project.json 首次迁移只复制不删不改；显式 --project 不迁移不劫持。
_DRAFT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

def _drafts_dir():
    d = os.path.join(DATA_DIR, "drafts")
    os.makedirs(d, exist_ok=True)
    return d

def _draft_path(draft_id):
    if not _DRAFT_ID_RE.match(str(draft_id or "")):
        raise ValueError("草稿 id 非法")
    return os.path.join(_drafts_dir(), str(draft_id) + ".json")

def _write_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)

def _draft_index():
    path = os.path.join(_drafts_dir(), "index.json")
    try:
        with open(path, encoding="utf-8") as f:
            idx = json.load(f)
        if isinstance(idx, dict):
            idx.setdefault("drafts", {})
            return idx
    except Exception:
        pass
    return {"current": None, "drafts": {}}

def _save_draft_index(idx):
    _write_json_atomic(os.path.join(_drafts_dir(), "index.json"), idx)

def _draft_files():
    out = []
    for name in os.listdir(_drafts_dir()):
        if name.endswith(".json") and name != "index.json":
            out.append(name[:-5])
    return out

def _drafts_init():
    """选定当前草稿并把 STATE.project_path 指过去（proj() 首次加载时）。
    无草稿且有旧 project.json -> 复制迁移为草稿（原文件保留不动）；
    无草稿无旧文件 -> 新建首个草稿文件路径（内容由 proj() 创建）。"""
    idx = _draft_index()
    files = _draft_files()
    if not files:
        draft_id = uuid.uuid4().hex[:16]
        dest = _draft_path(draft_id)
        migrated = False
        if os.path.isfile(LEGACY_PROJECT_PATH):
            shutil.copyfile(LEGACY_PROJECT_PATH, dest)  # 只复制，不删不改原文件
            migrated = True
        idx["current"] = draft_id
        idx["drafts"][draft_id] = {"created": time.time(), "migrated_from_legacy": migrated}
        _save_draft_index(idx)
        STATE["draft_id"] = draft_id
        STATE["project_path"] = dest
        return
    current = idx.get("current")
    if current not in files:
        current = max(files, key=lambda i: os.path.getmtime(_draft_path(i)))
        idx["current"] = current
        _save_draft_index(idx)
    STATE["draft_id"] = current
    STATE["project_path"] = _draft_path(current)

def _draft_meta_one(draft_id, idx):
    path = _draft_path(draft_id)
    name, duration_s, clips, corrupt = draft_id, 0.0, 0, False
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        name = raw.get("name") or draft_id
        fps = (raw.get("fps_num") or raw.get("fps") or 30) / (raw.get("fps_den") or 1)
        end_f = 0
        for t in raw.get("tracks", []):
            for c in t.get("clips", []):
                clips += 1
                dur_f = c.get("dur_f")
                if dur_f is None:
                    dur_f = max(1, round((c.get("out_f", 0) - c.get("in_f", 0))
                                         / float(c.get("speed") or 1)))
                end_f = max(end_f, int(c.get("start_f", 0)) + int(dur_f))
        duration_s = round(end_f / fps, 3) if fps else 0.0
    except Exception:
        corrupt = True
    if draft_id == STATE["draft_id"] and STATE["project"] is not None:
        name = STATE["project"].get("name") or name
        duration_s = round(engine.project_duration(STATE["project"]), 3)
        clips = sum(len(t["clips"]) for t in STATE["project"]["tracks"])
    mtime = os.path.getmtime(path) if os.path.exists(path) else 0
    return {"id": draft_id, "name": name, "modified": mtime,
            "modified_text": time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime else "",
            "duration_s": duration_s, "clips": clips, "corrupt": corrupt,
            "current": draft_id == STATE["draft_id"],
            "created": (idx.get("drafts", {}).get(draft_id) or {}).get("created"),
            "migrated_from_legacy": bool(
                (idx.get("drafts", {}).get(draft_id) or {}).get("migrated_from_legacy"))}

def draft_list():
    if not STATE["explicit_project"] and STATE["project"] is None:
        proj()  # 触发迁移/选定当前草稿，列表才有 current 标记
    idx = _draft_index()
    items = [_draft_meta_one(i, idx) for i in _draft_files()]
    items.sort(key=lambda x: x["modified"], reverse=True)
    return {"drafts": items, "current_id": STATE["draft_id"],
            "recovered": STATE["recovered"],
            "last_saved_at": STATE["last_saved_at"]}

def draft_meta():
    return {"id": STATE["draft_id"], "recovered": STATE["recovered"],
            "last_saved_at": STATE["last_saved_at"]}

def _switch_to_draft(draft_id, loaded=None):
    """切换当前草稿：调用方已 persist 旧工程；先加载成功才改 STATE。"""
    path = _draft_path(draft_id)
    project = loaded if loaded is not None else engine.load_project(path)
    idx = _draft_index()
    idx["current"] = draft_id
    idx["drafts"].setdefault(draft_id, {"created": time.time()})
    _save_draft_index(idx)
    STATE["project"] = project
    STATE["project_path"] = path
    STATE["draft_id"] = draft_id
    STATE["dirty"] = False
    _session_touch()
    return project

def _persist_current_if_loaded():
    if STATE["project"] is not None:
        persist()

def draft_new(d):
    _persist_current_if_loaded()
    name = str(d.get("name") or "未命名工程").strip() or "未命名工程"
    project = engine.new_project(name, d.get("width", 1280),
                                 d.get("height", 720), d.get("fps", 30))
    draft_id = uuid.uuid4().hex[:16]
    engine.save_project(project, _draft_path(draft_id))
    _switch_to_draft(draft_id, loaded=project)
    STATE["last_saved_at"] = time.time()
    return {"draft_id": draft_id, "info": engine.project_info(project)}

def draft_open(d):
    draft_id = str(d.get("id") or "")
    path = _draft_path(draft_id)
    if not os.path.isfile(path):
        raise ValueError("草稿不存在（可能已被删除）")
    if draft_id == STATE["draft_id"] and STATE["project"] is not None:
        return {"draft_id": draft_id, "info": engine.project_info(STATE["project"])}
    loaded = engine.load_project(path)  # 先验可打开，失败不丢当前工程
    _persist_current_if_loaded()
    _switch_to_draft(draft_id, loaded=loaded)
    return {"draft_id": draft_id, "info": engine.project_info(loaded)}

def draft_rename(d):
    draft_id = str(d.get("id") or STATE["draft_id"] or "")
    name = str(d.get("name") or "").strip()
    if not name:
        raise ValueError("草稿名称不能为空")
    if len(name) > 80:
        raise ValueError("草稿名称太长（上限 80 字）")
    path = _draft_path(draft_id)
    if not os.path.isfile(path):
        raise ValueError("草稿不存在（可能已被删除）")
    if draft_id == STATE["draft_id"]:
        proj()["name"] = name
        persist()
    else:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        raw["name"] = name  # 只改名称字段，revision/历史原样保留
        _write_json_atomic(path, raw)
    return {"draft_id": draft_id, "name": name}

def draft_delete(d):
    draft_id = str(d.get("id") or "")
    path = _draft_path(draft_id)
    if not os.path.isfile(path):
        raise ValueError("草稿不存在（可能已被删除）")
    idx = _draft_index()
    switched_to = None
    if draft_id == STATE["draft_id"]:
        others = [i for i in _draft_files() if i != draft_id]
        if others:
            nxt = max(others, key=lambda i: os.path.getmtime(_draft_path(i)))
            loaded = engine.load_project(_draft_path(nxt))
            _switch_to_draft(nxt, loaded=loaded)
            switched_to = nxt
        else:
            project = engine.new_project()
            nxt = uuid.uuid4().hex[:16]
            engine.save_project(project, _draft_path(nxt))
            _switch_to_draft(nxt, loaded=project)
            switched_to = nxt
    os.remove(path)
    idx = _draft_index()
    idx["drafts"].pop(draft_id, None)
    if idx.get("current") == draft_id:
        idx["current"] = STATE["draft_id"]
    _save_draft_index(idx)
    return {"deleted": draft_id, "switched_to": switched_to}

# ---- 崩溃恢复标记 -----------------------------------------------------------
# 会话标记 .daycut-session.json：工程加载/落盘时 clean=false，正常关页
# （beforeunload 信标）/进程正常退出时 clean=true。启动时若上次 clean=false
# 且草稿还在 -> recovered 提示（内容已是自动保存的最新落盘状态）。
def _session_marker_path():
    return os.path.join(DATA_DIR, ".daycut-session.json")

def _session_write(clean):
    try:
        _write_json_atomic(_session_marker_path(), {
            "clean": bool(clean), "draft_id": STATE["draft_id"],
            "name": (STATE["project"] or {}).get("name"),
            "updated": time.time()})
    except Exception:
        pass

def _session_begin():
    if STATE["session_started"]:
        return
    STATE["session_started"] = True
    try:
        with open(_session_marker_path(), encoding="utf-8") as f:
            prev = json.load(f)
    except Exception:
        prev = None
    if prev and prev.get("clean") is False and prev.get("draft_id"):
        if os.path.isfile(os.path.join(_drafts_dir(), str(prev["draft_id"]) + ".json")):
            STATE["recovered"] = {"draft_id": prev["draft_id"],
                                  "name": prev.get("name"),
                                  "updated": prev.get("updated")}
    _session_write(False)

def _session_touch():
    if STATE["session_started"]:
        _session_write(False)

def _session_clean():
    _session_write(True)

atexit.register(_session_clean)

# ---- v0.4.2 engine adapters -------------------------------------------------
# Preferred engine contract (engine line owns engine.py):
#   remove_transition(p, transition_id)      ripple_close_gaps(p, track_id)
#   split_audio(p, clip_id)                  freeze_frame(p, clip_id, at, duration)
#   reverse_clip/flip_clip/rotate_clip(p, clip_id, value)  (or reverse/flip/rotate)
#   add_marker(p, at_seconds) / remove_marker(p, marker_id) / clear_markers(p)
#   export_mp4(..., width=None, height=None, fps=None, codec="h264", crf=20)
# Adapters inspect the live signature, try the known name variants, and fall
# back to composing existing engine calls so the UI never dead-ends while the
# engine side lands. A fallback that cannot take effect raises (the POST
# transaction then restores the pre-op snapshot).
def _engine_fn(*names):
    for n in names:
        fn = getattr(engine, n, None)
        if callable(fn):
            return fn
    return None

def _params(fn):
    try:
        return list(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        return []

def _wrap_clip(r, key="clip"):
    if isinstance(r, dict) and "id" in r and ("media_id" in r or "start_f" in r):
        return {key: r}
    if isinstance(r, dict):
        return r
    return {key: r}

def _push_history(p):
    fn = getattr(engine, "_push_history", None)
    if callable(fn):
        fn(p)

def _sync(p, c):
    fn = getattr(engine, "_sync_mirrors", None)
    if callable(fn):
        fn(p, c)

def _find_transition(p, d):
    trs = p.get("transitions", [])
    tid = d.get("id") or d.get("transition_id")
    if tid:
        for x in trs:
            if x.get("id") == tid:
                return x
    a, b = d.get("clip_a") or d.get("a"), d.get("clip_b") or d.get("b")
    if a or b:
        for x in trs:
            if (not a or x.get("clip_a") == a) and (not b or x.get("clip_b") == b):
                return x
    raise ValueError("转场不存在（可能已被删除）")

def _subtitle_edit(p, d):
    """人机同改增量改一句字幕：revision 不符报冲突（409 通道），
    只动目标句，回执随响应返回。"""
    rev = d.get("revision")
    if rev is not None and int(rev) != int(p.get("revision") or 0):
        raise engine.ConflictError(
            f"工程已被改过（当前 revision {p.get('revision')}，"
            f"你基于 {rev}），请刷新后再改这一句")
    return engine.edit_subtitle(
        p, clip_id=d.get("id"), index=d.get("index"), text=d.get("text"),
        start=d.get("start"), duration=d.get("duration"),
        fontsize=d.get("fontsize"))

def _remove_transition(p, d):
    tr = _find_transition(p, d)
    fn = _engine_fn("remove_transition", "delete_transition")
    if fn:
        names = _params(fn)
        if len(names) >= 3:
            return {"transition": fn(p, tr["clip_a"], tr["clip_b"])}
        return {"transition": fn(p, tr["id"])}
    # Fallback: undo add_transition's overlap (B + followers shift right).
    track = engine.get_track(p, tr["track_id"])
    dur = int(tr.get("duration_f") or 0)
    _, b = engine.find_clip(p, tr["clip_b"])
    old_b = int(b["start_f"])
    _push_history(p)
    p["transitions"] = [x for x in p.get("transitions", []) if x.get("id") != tr["id"]]
    for c in track["clips"]:
        if int(c["start_f"]) >= old_b:
            c["start_f"] = int(c["start_f"]) + dur
            _sync(p, c)
    track["clips"].sort(key=lambda z: z["start_f"])
    engine.validate_project(p)
    return {"transition": tr, "removed": tr["id"]}

def _ripple_close_gaps(p, d):
    tid = d.get("track_id") or d.get("id")
    if not tid:
        raise ValueError("贴紧空隙需要指定轨道 track_id")
    track = engine.get_track(p, tid)
    fn = _engine_fn("ripple_close_gaps", "close_gaps", "ripple_close")
    if fn:
        r = fn(p, tid) if len(_params(fn)) >= 2 else fn(p)
        return r if isinstance(r, dict) else {"track_id": tid, "result": r}
    # Fallback: pack clips left, preserving the first clip's position and
    # transition overlaps (B starts at A_end - transition duration).
    clips = sorted(track["clips"], key=lambda c: c["start_f"])
    if len(clips) < 2:
        return {"track_id": tid, "moved": []}
    trans = {(x.get("clip_a"), x.get("clip_b")): int(x.get("duration_f") or 0)
             for x in p.get("transitions", [])}
    _push_history(p)
    moved, prev = [], None
    for c in clips:
        if prev is not None:
            target = engine.clip_end_f(prev) - trans.get((prev["id"], c["id"]), 0)
            if int(c["start_f"]) != target:
                c["start_f"] = target
                _sync(p, c)
                moved.append(c["id"])
        prev = c
    track["clips"].sort(key=lambda z: z["start_f"])
    engine.validate_project(p)
    return {"track_id": tid, "moved": moved}

def _split_audio(p, d):
    cid = d["id"]
    fn = _engine_fn("split_audio", "extract_audio", "separate_audio")
    if fn:
        return _wrap_clip(fn(p, cid))
    track, c = engine.find_clip(p, cid)
    m = engine.get_media(p, c["media_id"]) if c.get("media_id") else None
    if not m or not m.get("has_audio"):
        raise ValueError("该片段没有可分离的音频")
    if track["kind"] == "audio":
        raise ValueError("音频轨片段无需分离音频")
    start_f, dur_f = int(c["start_f"]), engine.clip_dur_f(c)
    def fits(t):
        return not any(start_f < engine.clip_end_f(o) and int(o["start_f"]) < start_f + dur_f
                       for o in t["clips"])
    target = next((t for t in p["tracks"] if t["kind"] == "audio" and fits(t)), None)
    if target is None:
        target = engine.add_track(p, "audio")
    fps = engine.fps_float(p)
    new = engine.add_clip(p, c["media_id"], target["id"], start_f / fps,
                          c["in_f"] / fps, c["out_f"] / fps,
                          speed=c.get("speed", 1.0), volume=c.get("volume", 1.0))
    engine.set_clip(p, cid, volume=0)
    return {"clip": new, "source_id": cid, "track_id": target["id"]}

def _clip_flag_op(p, d, kind):
    cid = d["id"]
    _, c = engine.find_clip(p, cid)
    fields = {"reverse": ("reverse", "reversed"),
              "flip": ("flip_h", "flip", "hflip", "mirror"),
              "rotate": ("rotate", "rotation")}[kind]
    cur = next((c[f] for f in fields if f in c), None)
    if kind == "rotate":
        value = d.get("rotate", d.get("value", d.get("degrees")))
        value = ((int(cur or 0) + 90) % 360) if value is None else int(value) % 360
        if value not in (0, 90, 180, 270):
            raise ValueError("旋转角度须为 0/90/180/270")
    else:
        value = d.get(kind, d.get("value"))
        value = (not bool(cur)) if value is None else bool(value)
    names = {"reverse": ("reverse_clip", "set_reverse", "reverse"),
             "flip": ("flip_clip", "mirror_clip", "set_flip", "flip", "mirror"),
             "rotate": ("rotate_clip", "set_rotate", "rotate")}[kind]
    fn = _engine_fn(*names)
    if fn:
        r = fn(p, cid, value) if len(_params(fn)) >= 3 else fn(p, cid)
        return _wrap_clip(r)
    for f in fields:  # engine may accept the flag through set_clip
        r = engine.set_clip(p, cid, **{f: value})
        if isinstance(r, dict) and r.get(f) == value:
            return {"clip": r}
    raise ValueError(f"引擎暂不支持{ {'reverse':'倒放','flip':'镜像','rotate':'旋转'}[kind] }，请等引擎更新后再试")

def _freeze_frame(p, d):
    cid = d["id"]
    _, c = engine.find_clip(p, cid)
    fps = engine.fps_float(p)
    at = float(d.get("at", int(c["start_f"]) / fps))
    duration = float(d.get("duration", 3))
    if duration <= 0:
        raise ValueError("定格时长须大于 0")
    fn = _engine_fn("freeze_frame", "freeze_clip", "add_freeze_frame")
    if fn:
        names = _params(fn)
        kw = {}
        for n in names[1:]:
            if n in ("clip_id", "cid", "id"):
                kw[n] = cid
            elif n in ("at", "at_seconds", "time", "at_time"):
                kw[n] = at
            elif n in ("duration", "dur", "seconds"):
                kw[n] = duration
        return _wrap_clip(fn(p, **kw) if kw else fn(p, cid))
    # Fallback: render the frame to PNG, add it as image media on a free
    # video track at the freeze position.
    out_dir = os.path.join(DATA_DIR, "exports")
    os.makedirs(out_dir, exist_ok=True)
    out = os.path.join(out_dir, f"freeze_{uuid.uuid4().hex[:8]}.png")
    engine.render_frame(p, at, out)
    m = engine.add_media(p, out)
    start_f, dur_f = int(round(at * fps)), max(1, int(round(duration * fps)))
    def fits(t):
        return not any(start_f < engine.clip_end_f(o) and int(o["start_f"]) < start_f + dur_f
                       for o in t["clips"])
    target = next((t for t in p["tracks"] if t["kind"] == "video" and fits(t)), None)
    if target is None:
        target = engine.add_track(p, "video")
    new = engine.add_clip(p, m["id"], target["id"], at, 0, duration)
    return {"clip": new, "source_id": cid, "track_id": target["id"], "frame": out}

def _marker_frame(p, d):
    if d.get("f") is not None:
        return int(d["f"])
    if d.get("frame") is not None:
        return int(d["frame"])
    at = d.get("at", d.get("time", 0))
    return int(round(float(at) * engine.fps_float(p)))

def _marker_add(p, d):
    frame = _marker_frame(p, d)
    if frame < 0:
        raise ValueError("标记点不能为负")
    fn = _engine_fn("add_marker", "marker_add")
    if fn:
        names = _params(fn)
        at = frame / engine.fps_float(p)
        r = fn(p, frame) if any(n in ("f", "frame", "frame_f") for n in names) else fn(p, at)
        if isinstance(r, dict) and "marker" in r:
            return {**r, "duplicate": bool(r.get("updated"))}
        return {"marker": r, "markers": p.get("markers", [])}
    markers = p.setdefault("markers", [])
    for mk in markers:
        mf = mk.get("f", mk.get("frame")) if isinstance(mk, dict) else mk
        if mf is not None and int(mf) == frame:
            return {"marker": mk, "markers": markers, "duplicate": True}
    mk = {"id": "m_" + uuid.uuid4().hex[:8], "f": frame,
          "at": round(frame / engine.fps_float(p), 3), "label": d.get("label", "")}
    markers.append(mk)
    markers.sort(key=lambda x: x.get("f", 0) if isinstance(x, dict) else x)
    return {"marker": mk, "markers": markers}

def _marker_remove(p, d):
    fn = _engine_fn("remove_marker", "delete_marker", "marker_remove")
    if fn:
        names = _params(fn)
        if "f" in names and (d.get("f") is not None or d.get("at") is not None):
            return fn(p, f=_marker_frame(p, d))
        if d.get("id") or d.get("marker_id"):
            r = fn(p, d.get("id") or d.get("marker_id"))
            return r if isinstance(r, dict) else {"removed": r, "markers": p.get("markers", [])}
    markers = p.get("markers", [])
    mid = d.get("id") or d.get("marker_id")
    frame = _marker_frame(p, d) if (d.get("f") is not None or d.get("at") is not None) else None
    keep = [mk for mk in markers if not (
        (mid and isinstance(mk, dict) and mk.get("id") == mid) or
        (frame is not None and int(mk.get("f", mk.get("frame", -1)) if isinstance(mk, dict) else mk) == frame))]
    if len(keep) == len(markers):
        raise ValueError("标记点不存在")
    p["markers"] = keep
    return {"markers": keep}

def _marker_clear(p, d):
    fn = _engine_fn("clear_markers", "markers_clear")
    if fn:
        fn(p)
    else:
        _push_history(p)
        p["markers"] = []
    return {"markers": p.get("markers", [])}

def _export_params(d):
    """Validate/normalize export preset params from the UI (v0.4.2 #8)."""
    def _dim(v, name):
        if v is None:
            return None
        v = int(v)
        if not (16 <= v <= 7680):
            raise ValueError(f"导出{name}须在 16~7680 之间（收到 {v}）")
        return v - v % 2  # yuv420p needs even dims
    width, height = _dim(d.get("width"), "宽度"), _dim(d.get("height"), "高度")
    if (width is None) != (height is None):
        raise ValueError("导出分辨率须同时给 width 与 height")
    fps = d.get("fps")
    if fps is not None:
        fps = float(fps)
        if not (1 <= fps <= 240):
            raise ValueError(f"导出帧率非法：{fps}")
    crf = int(d.get("crf", 20))
    if not (0 <= crf <= 51):
        raise ValueError(f"导出 crf 须在 0~51 之间（收到 {crf}）")
    preset = d.get("preset", "veryfast")
    if preset not in ("ultrafast", "superfast", "veryfast", "faster", "fast",
                      "medium", "slow", "slower", "veryslow"):
        raise ValueError(f"导出预设非法：{preset}")
    codec_raw = str(d.get("codec") or "h264").lower()
    codec = {"h264": "h264", "libx264": "h264", "avc": "h264",
             "h265": "h265", "libx265": "h265", "hevc": "h265"}.get(codec_raw)
    if codec is None:
        raise ValueError(f"导出编码非法：{codec_raw}（支持 h264 / h265）")
    # v0.5 区域导出：range_start/range_end（秒，兼容 from/to 与 range 对象）
    rng = d.get("range") if isinstance(d.get("range"), dict) else {}
    def _sec(v, name):
        if v is None:
            return None
        v = float(v)
        if v < 0:
            raise ValueError(f"区域导出{name}不能为负（收到 {v}）")
        return v
    range_start = _sec(d.get("range_start", d.get("from", rng.get("start"))), "入点")
    range_end = _sec(d.get("range_end", d.get("to", rng.get("end"))), "出点")
    if range_start is not None and range_end is not None and range_end <= range_start:
        raise ValueError("区域导出出点须大于入点")
    return {"width": width, "height": height, "fps": fps,
            "crf": crf, "preset": preset, "codec": codec,
            "range_start": range_start, "range_end": range_end}

def _export_kwargs(params, progress_cb):
    """Map normalized params onto the live engine.export_mp4 signature.
    Raises before rendering if a requested non-default param is unsupported,
    instead of silently exporting something else."""
    names = _params(engine.export_mp4)
    kw = {}
    if "crf" in names:
        kw["crf"] = params["crf"]
    if "preset" in names:
        kw["preset"] = params["preset"]
    if "progress_cb" in names:
        kw["progress_cb"] = progress_cb
    for k in ("width", "height", "fps", "range_start", "range_end"):
        if params.get(k) is not None:
            if k not in names:
                raise ValueError(f"引擎暂不支持导出参数 {k}，请等引擎更新后再试")
            kw[k] = params[k]
    if params["codec"] != "h264" or "codec" in names:
        if "codec" not in names:
            raise ValueError("引擎暂不支持导出编码选择（H.265），请等引擎更新后再试")
        # Accept both spellings: pass whichever the engine source checks for.
        try:
            src = inspect.getsource(engine.export_mp4)
        except (TypeError, OSError):
            src = ""
        short, lib = params["codec"], "libx" + params["codec"][1:]
        kw["codec"] = short if re.search(r"""['"]%s['"]""" % short, src) or lib not in src else lib
    return kw


# ---- v0.5 ASR 字幕（异步任务模式同 export：启动即返回，状态轮询） ----------
def _asr_require():
    if asr_mod is None:
        raise ValueError("本地语音识别模块不可用（app/asr.py 缺失或加载失败："
                         + str(ASR_IMPORT_ERROR) + "），请更新 DayCut 后重试")
    return asr_mod

def asr_status():
    if asr_mod is None:
        return {"ok": False, "state": "unavailable",
                "message": "本地语音识别模块不可用（app/asr.py 缺失），请更新 DayCut 后重试",
                "guide": None, "catalog": []}
    return asr_mod.detect()

def _asr_download_start(d):
    asr = _asr_require()
    kind = str(d.get("kind") or "model")
    if kind not in ("model", "binary"):
        raise ValueError("下载类型须为 model（模型）或 binary（识别程序）")
    model = str(d.get("model") or asr.DEFAULT_MODEL)
    if kind == "model" and model not in asr.MODEL_CATALOG:
        raise ValueError(f"未知识别模型：{model}，可选：" + "、".join(asr.MODEL_CATALOG))
    job = STATE["asr_download"]
    if job["running"]:
        return {"download": job}
    total = asr.MODEL_CATALOG[model]["bytes"] if kind == "model" else None
    STATE["asr_download"] = {"running": True, "pct": 0, "kind": kind,
                             "model": model if kind == "model" else None,
                             "downloaded": 0, "total": total,
                             "result": None, "error": None}
    def progress(info):
        STATE["asr_download"].update(
            pct=info.get("pct") or 0, downloaded=info.get("downloaded"),
            total=info.get("total") or total)
    def run():
        try:
            if kind == "model":
                r = asr.download_model(model, progress_cb=progress)
            else:
                r = asr.download_binary(progress_cb=progress)
            STATE["asr_download"].update(running=False, pct=100, result=r)
        except Exception as e:
            STATE["asr_download"].update(running=False, error=str(e))
    threading.Thread(target=run, daemon=True).start()
    return {"download": STATE["asr_download"]}

def _asr_transcribe_start(d):
    asr = _asr_require()
    clip_id = d.get("clip_id") or d.get("clip") or None
    media_id = d.get("media_id") or d.get("media") or None
    if not clip_id and not media_id:
        raise ValueError("请先选要识别的片段或素材")
    diarize = bool(d.get("diarize"))
    script_text = str(d.get("script_text") or "")
    backend = str(d.get("backend") or "auto")
    if script_text.strip() and backend == "openasr" and \
            not asr.find_openasr()[0]:
        raise ValueError(asr.OPENASR_GUIDE)
    if diarize and not asr.find_openasr()[0]:
        raise ValueError(asr.OPENASR_GUIDE)
    st = asr.detect()
    if not st["ok"] and not (diarize or
                             (script_text.strip() and backend == "openasr")):
        raise ValueError(st["message"] + "。请先在字幕页按引导一键下载模型/识别程序。")
    job = STATE["asr_transcribe"]
    if job["running"]:
        return {"transcribe": job}
    language = str(d.get("language") or asr.DEFAULT_LANGUAGE)
    apply = d.get("apply", True) is not False
    replace = bool(d.get("replace"))
    fontsize = int(d.get("fontsize") or 28)
    # 快照上识别（长任务不占 LOCK、不挡编辑），落轨时再加锁写当前工程；
    # 识别期间工程被改过则 result.revision_changed=true 明示时间可能偏移。
    snap = engine.export_snapshot(proj())
    base_revision = snap.get("revision")
    STATE["asr_transcribe"] = {"running": True, "pct": 0, "stage": "extract",
                               "clip_id": clip_id, "media_id": media_id,
                               "result": None, "error": None}
    def progress(info):
        upd = {"stage": info.get("stage")}
        if info.get("pct") is not None:
            upd["pct"] = info["pct"]
        STATE["asr_transcribe"].update(upd)
    def run():
        try:
            if script_text.strip():
                plan = asr.plan_align(snap, script_text,
                                      media_id=media_id, clip_id=clip_id,
                                      language=language, backend=backend,
                                      progress_cb=progress)
            else:
                plan = asr.plan_transcribe(snap, media_id=media_id,
                                           clip_id=clip_id,
                                           language=language,
                                           diarize=diarize,
                                           progress_cb=progress)
            if apply:
                with LOCK:
                    changed = proj().get("revision") != base_revision
                    r = asr.apply_segments_to_project(
                        proj(), plan, fontsize=fontsize, replace=replace)
                    persist()
                    r = dict(r)
                    r["revision_changed"] = changed
            else:
                r = {"segments": plan["segments"], "added_count": 0,
                     "model": plan.get("model"), "preview": True}
            STATE["asr_transcribe"].update(running=False, pct=100,
                                           stage="done", result=r)
        except Exception as e:
            STATE["asr_transcribe"].update(running=False, error=str(e))
    threading.Thread(target=run, daemon=True).start()
    return {"transcribe": STATE["asr_transcribe"]}

# ---- v0.6 复合/多机位/模板/贴纸特效花字/智能三件 --------------------------
def _templates_dir():
    d = os.path.join(DATA_DIR, "templates")
    os.makedirs(d, exist_ok=True)
    return d

def _template_assets_dir():
    d = os.path.join(DATA_DIR, "template-assets")
    os.makedirs(d, exist_ok=True)
    return d

def _sticker_assets_dir():
    d = os.path.join(DATA_DIR, "stickers")
    os.makedirs(d, exist_ok=True)
    return d

def template_apply_draft(d):
    """模板画廊点选 -> 生成新草稿并切换（当前草稿先自动保存，不覆盖）。"""
    name = str(d.get("name") or "").strip()
    if not name:
        raise ValueError("请先选一个模板")
    _persist_current_if_loaded()
    project = engine.apply_template(
        name, templates_dir=_templates_dir(),
        assets_dir=_template_assets_dir(),
        project_name=str(d.get("project_name") or "").strip() or None)
    draft_id = uuid.uuid4().hex[:16]
    engine.save_project(project, _draft_path(draft_id))
    _switch_to_draft(draft_id, loaded=project)
    STATE["last_saved_at"] = time.time()
    return {"draft_id": draft_id, "template": name,
            "info": engine.project_info(project),
            "slots": (project.get("template") or {}).get("slots", [])}

def _compound_inner_locate(comp, inner_id):
    for t in comp.get("tracks", []):
        for c in t.get("clips", []):
            if c.get("id") == inner_id:
                return t, c
    raise ValueError(f"复合片段内没有片段 {inner_id}（可能已被删除）")

def _compound_refresh_span(p, outer):
    comp = outer["compound"]
    ends = [engine.clip_end_f(c) for t in comp.get("tracks", [])
            for c in t.get("clips", [])]
    span = max([1] + ends)
    comp["span_f"] = int(span)
    if int(outer["out_f"]) > span:
        outer["out_f"] = int(span)
    if int(outer["in_f"]) >= int(outer["out_f"]):
        outer["in_f"] = max(0, int(outer["out_f"]) - 1)
    for t in comp.get("tracks", []):
        t["clips"].sort(key=lambda z: z["start_f"])
        for c in t["clips"]:
            _sync(p, c)
    _sync(p, outer)
    return span

def _compound_check_inner_overlap(comp, track, clip):
    """子时间线同轨重叠拒绝（内部转场重叠量以内放行，同外层语义）。"""
    if track["kind"] not in ("video", "audio"):
        return
    trans = {(x.get("clip_a"), x.get("clip_b")): int(x.get("duration_f") or 0)
             for x in comp.get("transitions", [])}
    s, e = int(clip["start_f"]), engine.clip_end_f(clip)
    for o in track.get("clips", []):
        if o["id"] == clip["id"]:
            continue
        os_, oe = int(o["start_f"]), engine.clip_end_f(o)
        if s < oe and os_ < e:
            overlap = min(e, oe) - max(s, os_)
            allowed = max(trans.get((clip["id"], o["id"]), 0),
                          trans.get((o["id"], clip["id"]), 0))
            if overlap > allowed:
                raise ValueError(
                    f"子时间线 {track['id']} 轨上与内部片段 {o['id']} 重叠，"
                    "请换个位置（内部转场重叠除外）")

def compound_edit(p, d):
    """双击复合进入子时间线后的内编辑：rename/move/trim/remove/set。
    一次撤销步；改完重算 span_f 并整工程校验，失败由 POST 事务回滚。"""
    _t, outer = engine.find_clip(p, str(d.get("id") or ""))
    comp = outer.get("compound")
    if not isinstance(comp, dict):
        raise ValueError("该片段不是复合片段，无法进入子时间线编辑")
    op = str(d.get("op") or "")
    if op == "rename":
        name = str(d.get("name") or "").strip()
        if not name:
            raise ValueError("复合片段名称不能为空")
        _push_history(p)
        comp["name"] = name[:100]
        _compound_refresh_span(p, outer)
        engine.validate_project(p)
        return {"compound": {"id": outer["id"], "name": comp["name"],
                             "span_f": comp["span_f"]}}
    inner_id = str(d.get("inner_id") or "")
    track, clip = _compound_inner_locate(comp, inner_id)
    if op == "remove":
        total = sum(len(t.get("clips", [])) for t in comp.get("tracks", []))
        if total <= 1:
            raise ValueError("复合片段至少保留 1 个内部片段；要拆开请用解组")
        _push_history(p)
        track["clips"] = [c for c in track["clips"] if c["id"] != inner_id]
        comp["transitions"] = [x for x in comp.get("transitions", [])
                               if inner_id not in (x.get("clip_a"),
                                                   x.get("clip_b"))]
        span = _compound_refresh_span(p, outer)
        engine.validate_project(p)
        return {"removed": inner_id, "span_f": span}
    if op not in ("move", "trim", "set"):
        raise ValueError(f"未知复合内编辑操作：{op}（rename/move/trim/remove/set）")
    # 先全校验再落历史（失败不留撤销步）
    new_start = new_in = new_out = None
    if op == "move":
        if d.get("start") is None:
            raise ValueError("子时间线移动须给 start（秒）")
        new_start = engine.s2f(p, float(d["start"]))
        if new_start < 0:
            raise ValueError("内部片段起始不能为负")
    if op == "trim":
        new_in = (engine.s2f(p, float(d["in_point"]))
                  if d.get("in_point") is not None else int(clip["in_f"]))
        new_out = (engine.s2f(p, float(d["out_point"]))
                   if d.get("out_point") is not None else int(clip["out_f"]))
        if new_in < 0:
            raise ValueError("内部片段入点不能为负")
        if new_out <= new_in:
            raise ValueError("内部片段出点必须大于入点")
        m = (engine.get_media(p, clip["media_id"])
             if clip.get("media_id") else None)
        if m and m["kind"] != "image" \
                and new_out > engine.s2f(p, m["duration"]) + 1:
            raise ValueError("内部片段出点超出媒体时长")
        if clip.get("compound") and new_out > int(
                clip["compound"].get("span_f") or 0) + 1:
            raise ValueError("内部复合片段出点超出其子时间线时长")
    set_fields = {}
    if op == "set":
        for k in ("speed", "volume", "opacity"):
            if k in d and d[k] is not None:
                set_fields[k] = float(d[k])
        if "speed" in set_fields and not (0.1 <= set_fields["speed"] <= 10):
            raise ValueError("内部片段速度须在 0.1~10 之间")
        if "volume" in set_fields and not (0 <= set_fields["volume"] <= 4):
            raise ValueError("内部片段音量须在 0~4 之间")
        if "opacity" in set_fields and not (0 <= set_fields["opacity"] <= 1):
            raise ValueError("内部片段不透明度须在 0~1 之间")
        if "text" in d:
            if track["kind"] not in ("title", "subtitle"):
                raise ValueError("只有标题/字幕内部片段可改文字")
            if not str(d["text"]).strip():
                raise ValueError("文字不能为空")
            set_fields["text"] = str(d["text"])[:500]
        if not set_fields:
            raise ValueError("没有要改的内部片段字段")
    _push_history(p)
    if new_start is not None:
        clip["start_f"] = int(new_start)
    if op == "trim":
        clip["in_f"], clip["out_f"] = int(new_in), int(new_out)
        dur_f = engine.clip_dur_f(clip)
        for ch in list((clip.get("keyframes") or {}).keys()):
            clip["keyframes"][ch] = [
                kf for kf in clip["keyframes"][ch] if int(kf["f"]) <= dur_f]
    clip.update(set_fields)
    _compound_check_inner_overlap(comp, track, clip)
    span = _compound_refresh_span(p, outer)
    engine.validate_project(p)
    return {"clip": clip, "track_id": track["id"], "span_f": span}

def multicam_remove_cut(p, d):
    groups = p.get("multicam", []) or []
    gid = d.get("group_id") or d.get("id")
    g = next((x for x in groups if x["id"] == gid), None) if gid \
        else (groups[-1] if groups else None)
    if g is None:
        raise ValueError("多机位组不存在，请先创建多机位组")
    if d.get("at") is None and d.get("at_s") is None:
        raise ValueError("删切点须给 at（组内时间线秒）")
    at_f = engine.s2f(p, float(d.get("at", d.get("at_s"))))
    if not any(int(c["at_f"]) == at_f for c in g.get("cuts", [])):
        raise ValueError(f"{engine.f2s(p, at_f):.2f}s 处没有切机位点")
    _push_history(p)
    g["cuts"] = [c for c in g.get("cuts", []) if int(c["at_f"]) != at_f]
    engine.validate_project(p)
    return {"group_id": g["id"],
            "cuts": [{"at_s": round(engine.f2s(p, c["at_f"]), 3),
                      "angle": c["angle"]} for c in g["cuts"]]}

def multicam_delete_group(p, d):
    gid = str(d.get("group_id") or d.get("id") or "")
    groups = p.get("multicam", []) or []
    if not any(g["id"] == gid for g in groups):
        raise ValueError("多机位组不存在（可能已被删除）")
    _push_history(p)
    p["multicam"] = [g for g in groups if g["id"] != gid]
    engine.validate_project(p)
    return {"deleted": gid, "groups": engine.list_multicam(p)}

def v06_library():
    return {"stickers": engine.list_stickers(),
            "effects": engine.list_effects(),
            "title_presets": engine.list_title_presets(),
            "templates": engine.list_templates(
                templates_dir=_templates_dir()),
            "speaker_palette": list(engine.SPEAKER_PALETTE),
            "multicam": engine.list_multicam(proj())}

def sticker_preview_path(name, color):
    names = {s["name"]: s for s in engine.list_stickers()}
    if name not in names:
        raise ValueError(f"未知贴纸：{name}")
    col = str(color or names[name]["default_color"])
    if not re.fullmatch(r"#[0-9A-Fa-f]{6}", col):
        raise ValueError(f"贴纸颜色非法：{col}（须 #RRGGBB）")
    d = os.path.join(DATA_DIR, "sticker-previews")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"sticker_{name}_{col[1:].upper()}.png")
    if not os.path.isfile(path):
        engine.render_sticker_png(name, col, path, size=128)
    return path

# ---- v0.6 智能三件（异步任务同 ASR：启动即返回，状态轮询，结果入池） ----
def _smart_require():
    if smart_mod is None:
        raise ValueError("智能媒体模块不可用（app/smart.py 缺失或加载失败："
                         + str(SMART_IMPORT_ERROR) + "），请更新 DayCut 后重试")
    return smart_mod

def smart_status():
    if smart_mod is None:
        return {"ok": False, "any_ready": False, "capabilities": {},
                "message": "智能媒体模块不可用（app/smart.py 缺失），请更新 DayCut 后重试",
                "guide": None}
    return smart_mod.detect()

def _smart_download_start(d):
    smart = _smart_require()
    what = str(d.get("what") or "all")
    if what not in ("all", "runtime", "cutout", "separate", "tts", "piper"):
        raise ValueError("下载项须为 all/runtime/cutout/separate/tts/piper")
    job = STATE["smart_download"]
    if job["running"]:
        return {"download": job}
    STATE["smart_download"] = {"running": True, "pct": 0, "what": what,
                               "label": None, "downloaded": 0, "total": None,
                               "result": None, "error": None}
    def progress(info):
        STATE["smart_download"].update(
            pct=info.get("pct") or 0, label=info.get("label"),
            downloaded=info.get("downloaded"), total=info.get("total"))
    def run():
        try:
            r = smart.download(what, progress_cb=progress)
            slim = {k: v for k, v in r.items() if k != "status"}
            STATE["smart_download"].update(running=False, pct=100,
                                           result=slim)
        except Exception as e:
            STATE["smart_download"].update(running=False, error=str(e))
    threading.Thread(target=run, daemon=True).start()
    return {"download": STATE["smart_download"]}

def _smart_source_media(d):
    """抠像/分离对象：clip_id（选中片段）或 media_id（素材）二选一。"""
    p = proj()
    clip_id = d.get("clip_id") or d.get("clip")
    media_id = d.get("media_id") or d.get("media")
    if clip_id:
        _t, c = engine.find_clip(p, str(clip_id))
        if c.get("compound"):
            raise ValueError("复合片段不能直接智能处理，请先解组或选里面的素材")
        if not c.get("media_id"):
            raise ValueError("选中片段没有媒体（标题/字幕），请选图片/视频/音频片段")
        media_id = c["media_id"]
    if not media_id:
        raise ValueError("请先选要处理的片段或素材")
    return dict(engine.get_media(p, str(media_id)))

def _smart_capability_or_raise(kind):
    smart = _smart_require()
    st = smart.detect()
    cap = (st.get("capabilities") or {}).get(kind) or {}
    if not cap.get("ok"):
        raise ValueError((cap.get("message") or "智能能力未就绪")
                         + ("。" + cap["action_text"]
                            if cap.get("action_text") else ""))
    return smart

def _smart_out_path(kind, stem, ext):
    d = os.path.join(DATA_DIR, "smart-output", kind)
    os.makedirs(d, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", stem)[:40] or kind
    name = f"{safe}_{time.strftime('%H%M%S')}_{uuid.uuid4().hex[:6]}{ext}"
    return os.path.join(d, name)

def _smart_job_start(kind, d):
    if STATE["smart_job"]["running"]:
        return {"job": STATE["smart_job"]}
    smart = _smart_capability_or_raise(kind)  # 未就绪同步中文拒绝
    # 同步校验参数，错误立刻回界面，不进后台才发现
    plan = {}
    if kind == "cutout":
        m = _smart_source_media(d)
        if m["kind"] not in ("image", "video"):
            raise ValueError(f"抠像对象须为图片/视频（{m['name']} 是 {m['kind']}）")
        fmt = str(d.get("format") or ("png" if m["kind"] == "image" else "mov")).lower()
        if m["kind"] == "image":
            fmt = "png"
        elif fmt not in ("mov", "webm"):
            raise ValueError("抠像视频输出格式须为 mov（ProRes 透明，推荐叠加）或 webm")
        stem = os.path.splitext(m["name"])[0] + "_cutout"
        plan = {"media": m, "format": fmt,
                "out": _smart_out_path("cutout", stem, "." + fmt),
                "max_side": int(d.get("max_side") or 512)}
    elif kind == "separate":
        m = _smart_source_media(d)
        if not m.get("has_audio"):
            raise ValueError(f"素材「{m['name']}」没有音轨，无法分离人声")
        stem = os.path.splitext(m["name"])[0]
        out_dir = os.path.dirname(_smart_out_path("separate", stem, ""))
        plan = {"media": m, "out_dir": out_dir,
                "overlap": float(d.get("overlap") or 0.25)}
    elif kind == "tts":
        text = smart.validate_tts_text(str(d.get("text") or ""))
        speed = float(d.get("speed") or 1.0)
        if not (0.5 <= speed <= 2.0):
            raise ValueError(f"语速须在 0.5~2.0 之间（收到 {speed}）")
        plan = {"text": text, "speed": speed,
                "out": _smart_out_path("tts", "tts", ".wav")}
    else:
        raise ValueError(f"未知智能任务：{kind}")
    STATE["smart_job"] = {"running": True, "pct": 0, "kind": kind,
                          "stage": "start", "label": None,
                          "result": None, "error": None}
    def progress(info):
        upd = {"stage": info.get("stage"), "label": info.get("label")}
        if info.get("pct") is not None:
            upd["pct"] = info["pct"]
        STATE["smart_job"].update({k: v for k, v in upd.items()
                                   if v is not None})
    def run():
        try:
            if kind == "cutout":
                m = plan["media"]
                if m["kind"] == "image":
                    r = smart.cutout_image(m["path"], plan["out"],
                                           max_side=plan["max_side"],
                                           progress_cb=progress)
                else:
                    r = smart.cutout_video(m["path"], plan["out"],
                                           max_side=plan["max_side"],
                                           progress_cb=progress)
                outputs = [r["output"]]
            elif kind == "separate":
                r = smart.separate_vocals(plan["media"]["path"],
                                          out_dir=plan["out_dir"],
                                          overlap=plan["overlap"],
                                          progress_cb=progress)
                outputs = [r["vocals"], r["accompaniment"]]
            else:
                r = smart.tts(plan["text"], plan["out"],
                              speed=plan["speed"], progress_cb=progress)
                outputs = [r["output"]]
            # 结果入媒体池（加锁写当前工程并落盘，同 ASR 落轨模式）
            added = []
            with LOCK:
                for path in outputs:
                    media = engine.add_media(proj(), path)
                    added.append({"id": media["id"], "name": media["name"],
                                  "kind": media["kind"],
                                  "duration": media.get("duration")})
                persist()
            r = dict(r)
            r["media"] = added
            STATE["smart_job"].update(running=False, pct=100,
                                      stage="done", result=r)
        except Exception as e:
            STATE["smart_job"].update(running=False, error=str(e))
    threading.Thread(target=run, daemon=True).start()
    return {"job": STATE["smart_job"]}

class H(BaseHTTPRequestHandler):
    # HTTP/1.1 keep-alive (every response carries Content-Length, so
    # framing is unambiguous); hide Python version in Server header.
    protocol_version = "HTTP/1.1"
    server_version = "DayCut"
    sys_version = ""
    timeout = 60  # idle/slow socket deadline (per read, not per request)

    def version_string(self):
        return "DayCut"

    def log_message(self, *a): pass

    def handle(self):
        if not _CONN_SEM.acquire(blocking=False):
            try:
                body = json.dumps(
                    {"ok": False, "code": "busy",
                     "error": "服务繁忙（连接数已满），请稍后重试"},
                    ensure_ascii=False).encode("utf-8")
                self.request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Content-Type: application/json; charset=utf-8\r\n"
                    b"Retry-After: 1\r\nConnection: close\r\n"
                    b"Content-Length: " + str(len(body)).encode()
                    + b"\r\n\r\n" + body)
            except OSError:
                pass
            return
        try:
            super().handle()
        finally:
            _CONN_SEM.release()

    def _route(self):
        """(path, query-dict): routing ignores the query string, so
        /api/project?ts=1 and /media/<id>?proxy=1 both route (the old
        exact-match on self.path 404ed any cache-busting query)."""
        parts = urllib.parse.urlsplit(self.path)
        return (urllib.parse.unquote(parts.path),
                urllib.parse.parse_qs(parts.query))

    def _security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")

    def _send_bytes(self, body, content_type, code=200, extra=None,
                    cache="no-store"):
        # gzip for text payloads (index ~250KB, project JSON): only
        # when the client advertises it and the body is worth it.
        encoding = None
        if (len(body) >= 1024 and self.command != "HEAD"
                and "gzip" in (self.headers.get("Accept-Encoding") or "")
                and content_type.split(";")[0] in
                ("application/json", "text/html", "text/plain")):
            body = gzip.compress(body, compresslevel=6)
            encoding = "gzip"
        if code in (405, 411, 413, 415):
            # Body may be unread: close so it cannot poison the
            # next request on a keep-alive connection.
            self.close_connection = True
            extra = {**(extra or {}), "Connection": "close"}
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Cache-Control", cache)
        self._security_headers()
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        # HEAD: Content-Length still advertises the GET size.
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _json(self, obj, code=200, extra=None):
        if code >= 400 and isinstance(obj, dict) and "code" not in obj:
            obj = {**obj, "code": HttpError(code, "").code}
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(b, "application/json; charset=utf-8", code, extra)

    def _content_length(self, limit):
        if (self.headers.get("Transfer-Encoding") or "").lower() not in ("", "identity"):
            raise HttpError(411, "不支持分块传输编码，请带 Content-Length 重发")
        raw = self.headers.get("Content-Length")
        if raw is None:
            return 0
        try:
            n = int(raw)
        except ValueError:
            raise HttpError(400, "Content-Length 非法")
        if n < 0:
            raise HttpError(400, "Content-Length 非法")
        if n > limit:
            raise HttpError(413, f"请求体过大（上限 {limit // (1024 * 1024)}MB）")
        return n

    def _body(self, limit=MAX_JSON_BYTES):
        n = self._content_length(limit)
        chunks, left = [], n
        while left:
            chunk = self.rfile.read(min(left, 1 << 18))
            if not chunk:
                raise HttpError(400, "请求体不完整（连接提前结束）")
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)

    def _stream_body_to_file(self, dest, limit=MAX_UPLOAD_BYTES):
        """Upload straight to disk in chunks (was: whole 512MB in RAM)."""
        n = self._content_length(limit)
        written, left = 0, n
        with open(dest, "wb") as f:
            while left:
                chunk = self.rfile.read(min(left, 1 << 18))
                if not chunk:
                    raise HttpError(400, "上传不完整（连接提前结束）")
                f.write(chunk)
                written += len(chunk)
                left -= len(chunk)
            f.flush(); os.fsync(f.fileno())
        return written

    def do_HEAD(self):
        self.do_GET()

    def do_OPTIONS(self):
        self._send_bytes(b"", "text/plain", 204,
                         {"Allow": "GET, HEAD, POST, OPTIONS"})

    def _method_not_allowed(self):
        self._json({"ok": False,
                    "error": f"方法 {self.command} 不支持（只支持 GET/POST）"},
                   405, {"Allow": "GET, HEAD, POST, OPTIONS"})

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed

    def do_GET(self):
        path, qs = self._route()
        try:
            if path in ("/", "/index.html"):
                index = os.path.join(HERE, "static", "index.html")
                st = os.stat(index)
                etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
                if etag in (self.headers.get("If-None-Match") or ""):
                    self._send_bytes(b"", "text/html; charset=utf-8", 304,
                                     {"ETag": etag}, cache="no-cache")
                    return
                with open(index, "rb") as f:
                    b = f.read()
                self._send_bytes(b, "text/html; charset=utf-8", 200,
                                 {"ETag": etag,
                                  "Last-Modified": formatdate(st.st_mtime, usegmt=True)},
                                 cache="no-cache")
            elif path == "/api/health":
                # Liveness without loading the project or probing tools.
                self._json({"ok": True, "app": "DayCut·烛龙",
                            "version": VERSION,
                            "uptime_s": round(time.time() - _STARTED_AT, 1),
                            "project_loaded": STATE["project"] is not None,
                            "jobs": {k: bool(STATE[k]["running"]) for k in
                                     ("export", "asr_download",
                                      "asr_transcribe", "smart_download",
                                      "smart_job")}})
            elif path == "/api/project":
                with LOCK:
                    snap = engine.export_snapshot(proj())
                # Serialize outside the lock: holding it through json.dumps
                # of a 1000-clip project serialized 100 readers (p50 1s).
                self._json({"ok": True, "project": public_project(snap),
                            "info": engine.project_info(snap),
                            "draft": draft_meta()})
            elif path == "/api/info":
                self._json({"ok": True, "app": "DayCut·烛龙", "legacy_app": "CanvasPR",
                            "version": VERSION, "engine": engine.VERSION,
                            "font": engine.find_font(), "tools": engine.tool_status()})
            elif path == "/api/innovations":
                self._json({"ok": True, **engine.innovation_catalog()})
            elif path == "/api/innovate":
                name=(qs.get("name") or [""])[0]
                fn=engine.INNOVATIONS.get(name)
                if fn is None:
                    self._json({"ok": False, "error": f"未知创新 {name}，先看 /api/innovations"}, 404)
                else:
                    with LOCK:
                        snap = engine.export_snapshot(proj())
                    self._json({"ok": True, "result": fn(snap)})
            elif path == "/api/ai/status":
                cfg, _ = ai_mod.load_config()
                self._json({"ok": True, "ai": ai_mod.probe(cfg),
                            "settings": ai_mod.public_config(cfg),
                            "pull": ai_mod.pull_status()})
            elif path.startswith("/media/"):
                mid = path.split("/")[2]
                with LOCK:
                    m = dict(engine.get_media(proj(), mid))
                use_proxy = (qs.get("proxy") or [""])[0] == "1" and m.get("proxy_path")
                self._serve_file(m["proxy_path"] if use_proxy else m["path"])
            elif path == "/api/export/status":
                self._json({"ok": True, "export": _job_snapshot(STATE["export"])})
            elif path == "/api/drafts":
                with LOCK:
                    listing = draft_list()
                self._json({"ok": True, **listing})
            elif path == "/api/asr/status":
                self._json({"ok": True, "asr": asr_status(),
                            "download": _job_snapshot(STATE["asr_download"]),
                            "transcribe": _job_snapshot(STATE["asr_transcribe"])})
            elif path == "/api/project/compact":
                with LOCK:  # snapshot under lock, summarize outside it
                    snap = engine.export_snapshot(proj())
                self._json({"ok": True, "compact": engine.compact_summary(snap)})
            elif path.startswith("/api/media/waveform"):
                mid = (qs.get("media_id") or [""])[0]
                with LOCK:
                    _m = dict(engine.get_media(proj(), mid))
                self._json({"ok": True, "waveform":
                            engine.waveform({"media": [_m]}, mid)})
            elif path == "/api/v06/library":
                with LOCK:
                    lib = v06_library()
                self._json({"ok": True, **lib})
            elif path == "/api/templates":
                self._json({"ok": True, "templates": engine.list_templates(
                    templates_dir=_templates_dir())})
            elif path == "/api/smart/status":
                self._json({"ok": True, "smart": smart_status(),
                            "download": _job_snapshot(STATE["smart_download"]),
                            "job": _job_snapshot(STATE["smart_job"])})
            elif path.startswith("/api/sticker/preview"):
                path = sticker_preview_path(
                    (qs.get("name") or [""])[0],
                    (qs.get("color") or [""])[0] or None)
                self._serve_file(path)
            elif path.startswith("/exports/"):
                name = os.path.basename(path)
                self._serve_file(os.path.join(DATA_DIR, "exports", name))
            else:
                self._json({"ok": False, "error": "接口不存在"}, 404)
        except HttpError as e:
            self._json({"ok": False, "code": e.code, "error": str(e)}, e.status)
        except FileNotFoundError as e:
            self._json({"ok": False, "error": f"文件不存在：{e.filename or ''}"}, 404)
        except PermissionError as e:
            self._json({"ok": False, "error": f"没有权限访问文件：{e.filename or ''}"}, 403)
        except (ValueError, KeyError) as e:
            self._json({"ok": False, "error": str(e)}, 400)
        except BrokenPipeError:
            pass
        except Exception as e:
            self._json({"ok": False, "error": str(e)}, 500)
    def _serve_file(self, path):
        try:
            st = os.stat(path)
        except FileNotFoundError:
            self._json({"ok": False, "error": "文件不存在（可能已被移动或删除）"}, 404)
            return
        if not os.path.isfile(path):
            self._json({"ok": False, "error": "路径不是文件"}, 404)
            return
        size = st.st_size
        etag = f'"{st.st_mtime_ns:x}-{size:x}"'
        ct = {".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
              ".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
              ".aac": "audio/aac", ".png": "image/png", ".gif": "image/gif",
              ".webp": "image/webp", ".jpg": "image/jpeg",
              ".jpeg": "image/jpeg", ".srt": "text/plain; charset=utf-8",
              ".txt": "text/plain; charset=utf-8"}.get(
                  os.path.splitext(path)[1].lower(), "application/octet-stream")
        cache = "private, must-revalidate"
        base = {"ETag": etag, "Accept-Ranges": "bytes",
                "Last-Modified": formatdate(st.st_mtime, usegmt=True)}
        rng = (self.headers.get("Range") or "").strip()
        # If-Range: stale validator -> ignore Range, send the whole file
        # (splicing ranges from two versions corrupts media playback).
        if_range = self.headers.get("If-Range")
        if rng and if_range and if_range.strip() not in (etag, base["Last-Modified"]):
            rng = ""
        if not rng and etag in (self.headers.get("If-None-Match") or ""):
            self._send_bytes(b"", ct, 304, base, cache=cache)
            return
        start, end, partial = 0, size - 1, False
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng) if rng else None
        if m and (m.group(1) or m.group(2)):
            if not m.group(1):  # suffix range bytes=-N (N=0 is unsatisfiable)
                n = int(m.group(2))
                if n == 0 or size == 0:
                    self._send_bytes(b"", ct, 416,
                                     {**base, "Content-Range": f"bytes */{size}"},
                                     cache=cache)
                    return
                start, end = max(0, size - n), size - 1
            else:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
                end = min(end, size - 1)
                if size == 0 or start >= size or start > end:
                    self._send_bytes(b"", ct, 416,
                                     {**base, "Content-Range": f"bytes */{size}"},
                                     cache=cache)
                    return
            partial = True
        # Unknown/multi-range syntax: ignore Range per RFC 9110 (200 full).
        length = max(0, end - start + 1) if size else 0
        extra = dict(base)
        if partial:
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ct)
        self.send_header("Cache-Control", cache)
        self._security_headers()
        for k, v in extra.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(length))
        self.end_headers()
        if self.command == "HEAD" or length == 0:
            return
        # Stream in chunks: a 2GB export range used to be read whole
        # into RAM before the first byte went out.
        try:
            with open(path, "rb") as f:
                f.seek(start)
                left = length
                while left:
                    chunk = f.read(min(left, 1 << 18))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # player seeked away; not a server error

    def do_POST(self):
        with LOCK:
            self._post_locked()
    # -- C ledger: POST is transactional. A failed op must not poison the
    # in-memory project, and a persist conflict (external writer) must not
    # brick every later write: on persist failure memory is reloaded from
    # the project file, so the next POST self-heals on the file state.
    def _tx_snapshot(self):
        p = STATE["project"]
        if p is None:
            return (None, None, [], [], None, None, STATE["project_path"],
                    STATE["draft_id"])
        return (p, engine._snapshot(p), list(p.get("_undo", [])),
                list(p.get("_redo", [])), p.get("revision"),
                p.get("_loaded_revision"), STATE["project_path"],
                STATE["draft_id"])
    def _tx_restore(self, snap):
        p, state, undo, redo, rev, loaded, path, draft_id = snap
        if p is not None and state is not None:
            p.clear(); p.update(state)
            p["_undo"] = undo; p["_redo"] = redo
            p["revision"] = rev; p["_loaded_revision"] = loaded
        STATE["project"] = p; STATE["project_path"] = path
        STATE["draft_id"] = draft_id
    def _reload_from_disk(self):
        """Memory := file state (heals external-edit conflicts). If the
        file itself is unreadable, drop memory so /api/open or
        /api/project/new can recover instead of serving a poisoned state."""
        try:
            STATE["project"] = engine.load_project(STATE["project_path"])
            return True
        except Exception:
            STATE["project"] = None
            return False
    def _post_locked(self):
        # phase: "op" (mutation), "persist", "committed" (file written)
        phase = "op"; snap = None; mutating = True
        path, qs = self._route()
        try:
            if path == "/api/upload":
                name = os.path.basename((qs.get("name") or [""])[0]) or "upload.bin"
                up = os.path.join(DATA_DIR, "uploads"); os.makedirs(up, exist_ok=True)
                # A-6: never overwrite an earlier upload with the same name —
                # unique-ify (clip.mp4 -> clip_1.mp4 -> ...). Case-insensitive
                # check because the desktop target filesystem (Windows) is.
                existing = {x.lower() for x in os.listdir(up)}
                stem, ext = os.path.splitext(name)
                dest_name, n = name, 1
                while dest_name.lower() in existing:
                    dest_name = f"{stem}_{n}{ext}"; n += 1
                dest = os.path.join(up, dest_name)
                try:
                    self._stream_body_to_file(dest)
                except Exception:
                    try: os.remove(dest)
                    except OSError: pass
                    raise
                proj()  # ensure loaded before snapshot
                snap = self._tx_snapshot()
                try:
                    m = engine.add_media(proj(), dest)
                    phase = "persist"; persist(); phase = "committed"
                except Exception:
                    # rejected/failed upload: no orphan file, no poisoned media
                    try: os.remove(dest)
                    except OSError: pass
                    raise
                self._json({"ok": True, "media": m}); return
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype and ctype not in ("application/json", "text/plain"):
                raise HttpError(415, f"请求 Content-Type 应为 application/json（收到 {ctype}）")
            try:
                d = json.loads(self._body() or b"{}")
            except json.JSONDecodeError:
                self._json({"ok": False, "error": "请求 JSON 格式错误"}, 400); return
            if not isinstance(d, dict):
                self._json({"ok": False, "error": "请求体须为 JSON 对象"}, 400); return
            if path == "/api/open":
                # Recovery path: must work even if in-memory/file state is
                # broken, so don't proj() first. _open only assigns STATE
                # after a successful load, so failure leaves memory intact.
                r = self._open(d)
                self._json({"ok": True, "result": r,
                            "project": public_project(proj())}); return
            # v0.5 草稿/自动保存/ASR 异步：自带落盘语义，不走通用 persist
            if path in ("/api/drafts/new", "/api/project/new"):
                snap = self._tx_snapshot()
                r = draft_new(d)  # 新建草稿（旧工程先自动保存，不再覆盖）
                phase = "committed"
                self._json({"ok": True, "result": r,
                            "project": public_project(proj()),
                            "draft": draft_meta()}); return
            if path == "/api/drafts/open":
                snap = self._tx_snapshot()
                r = draft_open(d)
                phase = "committed"
                self._json({"ok": True, "result": r,
                            "project": public_project(proj()),
                            "draft": draft_meta()}); return
            if path == "/api/drafts/rename":
                r = draft_rename(d)
                self._json({"ok": True, "result": r,
                            "project": public_project(proj()),
                            "draft": draft_meta()}); return
            if path == "/api/drafts/delete":
                snap = self._tx_snapshot()
                r = draft_delete(d)
                phase = "committed"
                self._json({"ok": True, "result": r,
                            "project": public_project(proj()),
                            "draft": draft_meta()}); return
            if path == "/api/drafts/list":
                self._json({"ok": True, **draft_list()}); return
            if path == "/api/autosave":
                saved = False
                if STATE["dirty"] and STATE["project"] is not None:
                    persist(); saved = True
                self._json({"ok": True, "result": {
                    "saved": saved, "already_saved": not saved,
                    "revision": (STATE["project"] or {}).get("revision"),
                    "last_saved_at": STATE["last_saved_at"]}}); return
            if path == "/api/session/clean":
                _session_clean()
                self._json({"ok": True}); return
            if path == "/api/drafts/recovery-ack":
                STATE["recovered"] = None
                self._json({"ok": True}); return
            if path == "/api/asr/status":
                self._json({"ok": True, "asr": asr_status(),
                            "download": _job_snapshot(STATE["asr_download"]),
                            "transcribe": _job_snapshot(STATE["asr_transcribe"])}); return
            if path == "/api/asr/download":
                r = _asr_download_start(d)
                self._json({"ok": True, "result": r}); return
            if path == "/api/asr/transcribe":
                proj()  # 确保工程已加载（快照在启动函数内取）
                r = _asr_transcribe_start(d)
                self._json({"ok": True, "result": r}); return
            # v0.6 模板生成新草稿 / 智能三件异步：自带落盘语义
            if path == "/api/templates/apply":
                snap = self._tx_snapshot()
                r = template_apply_draft(d)
                phase = "committed"
                self._json({"ok": True, "result": r,
                            "project": public_project(proj()),
                            "draft": draft_meta()}); return
            if path == "/api/smart/status":
                self._json({"ok": True, "smart": smart_status(),
                            "download": _job_snapshot(STATE["smart_download"]),
                            "job": _job_snapshot(STATE["smart_job"])}); return
            if path == "/api/smart/download":
                r = _smart_download_start(d)
                self._json({"ok": True, "result": r}); return
            if path in ("/api/smart/cutout", "/api/smart/separate",
                             "/api/smart/tts"):
                proj()  # 确保工程已加载（结果入池时写当前工程）
                r = _smart_job_start(path.rsplit("/", 1)[1], d)
                self._json({"ok": True, "result": r}); return
            mutating = path not in ("/api/export", "/api/ai/settings",
                                         "/api/ai/generate", "/api/ai/pull",
                                         "/api/asr/segments",
                                         "/api/templates/save",
                                         "/api/multicam/list")
            if path == "/api/media/beats" and not d.get("apply_markers"):
                mutating = False  # 只检测不落标记：不改工程不落盘
            p = proj()
            if mutating:
                snap = self._tx_snapshot()
            routes = {
                "/api/media/add": lambda: {"media": engine.add_media(p, d["path"])},
                "/api/clip/add": lambda: {"clip": engine.add_clip(p, d["media_id"], d.get("track_id","V1"), d.get("start",0), d.get("in_point",0), d.get("out_point"))},
                "/api/clip/trim": lambda: {"clip": engine.trim_clip(p, d["id"], d.get("in_point"), d.get("out_point"))},
                "/api/clip/split": lambda: engine.split_clip(p, d["id"], d["at"]),
                "/api/clip/move": lambda: {"clip": engine.move_clip(p, d["id"], d["start"], d.get("track_id"))},
                "/api/clip/remove": lambda: engine.remove_clip(p, d["id"], d.get("ripple", False)),
                "/api/clip/duplicate": lambda: {"clip": engine.duplicate_clip(p, d["id"])},
                "/api/clip/set": lambda: {"clip": engine.set_clip(p, d["id"], **{k: d[k] for k in ("speed","volume","opacity","brightness","contrast","saturation","hue","text","reverse","flip_h","flip_v","rotate","speed_curve","mask","chroma") if k in d})},
                "/api/clip/batch": lambda: {"batch": engine.batch_ops(p, d["ids"], d["op"], d.get("params"))},
                "/api/project/magnetic": lambda: engine.set_magnetic(p, d["enabled"]),
                "/api/project/canvas": lambda: engine.set_canvas(p, d.get("width"), d.get("height"), d.get("ratio")),
                "/api/media/beats": lambda: {"beats": engine.apply_beats(p, d["media_id"], bool(d.get("apply_markers")))},
                "/api/asr/cut": lambda: {"cut": _asr_require().cut_by_transcript(p, delete_segments=d.get("delete_segments"), delete_texts=d.get("delete_texts"), pad=d.get("pad", 0.0), ripple=d.get("ripple", True) is not False)},
                "/api/asr/segments": lambda: {"segments": _asr_require().subtitle_segments(p)},
                "/api/transition/add": lambda: {"transition": engine.add_transition(p, d["a"], d["b"], d.get("duration",1), d.get("type","cross_dissolve"))},
                "/api/transition/remove": lambda: _remove_transition(p, d),
                "/api/track/ripple-close-gaps": lambda: _ripple_close_gaps(p, d),
                "/api/track/close-gaps": lambda: _ripple_close_gaps(p, d),
                "/api/clip/split-audio": lambda: _split_audio(p, d),
                "/api/clip/reverse": lambda: _clip_flag_op(p, d, "reverse"),
                "/api/clip/flip": lambda: _clip_flag_op(p, d, "flip"),
                "/api/clip/rotate": lambda: _clip_flag_op(p, d, "rotate"),
                "/api/clip/freeze-frame": lambda: _freeze_frame(p, d),
                "/api/clip/freeze": lambda: _freeze_frame(p, d),
                "/api/marker/add": lambda: _marker_add(p, d),
                "/api/marker/remove": lambda: _marker_remove(p, d),
                "/api/marker/clear": lambda: _marker_clear(p, d),
                "/api/title/add": lambda: {"title": engine.add_title(p, d["text"], d.get("start",0), d.get("duration",3), d.get("fontsize",48), d.get("color","white"))},
                "/api/undo": lambda: engine.undo(p),
                "/api/redo": lambda: engine.redo(p),
                "/api/save": lambda: engine.save_project(p, d.get("path") or STATE["project_path"]),
                "/api/export": lambda: self._export_async(d),
                "/api/clip/keyframe/set": lambda: {"clip": engine.set_keyframe(p, d["id"], d["channel"], d["at"], d["value"], d.get("ease","linear"))},
                "/api/clip/keyframe/remove": lambda: {"clip": engine.remove_keyframe(p, d["id"], d["channel"], d["at"])},
                "/api/clip/transform": lambda: {"clip": engine.set_transform(p, d["id"], d.get("x"), d.get("y"), d.get("scale"), d.get("crop"))},
                "/api/clip/autocut": lambda: {"autocut": engine.autocut(p, d["id"], d.get("threshold_db",-40), d.get("min_silence",0.4), d.get("margin",0.1))},
                "/api/track/add": lambda: {"track": engine.add_track(p, d.get("kind","video"))},
                "/api/media/remove": lambda: {"media": engine.remove_media(p, d["id"])},
                "/api/track/remove": lambda: {"track": engine.remove_track(p, d["id"])},
                "/api/track/set": lambda: {"track": engine.set_track_volume(p, d["id"], d["volume"])},
                "/api/subtitle/add": lambda: {"subtitle": engine.add_subtitle(p, d["text"], d.get("start",0), d.get("duration",2), d.get("fontsize",28))},
                "/api/subtitle/edit": lambda: {"subtitle_edit": _subtitle_edit(p, d)},
                "/api/subtitle/import": lambda: {"import": engine.import_subtitles(p, d["path"], d.get("fontsize",28))},
                "/api/subtitle/export-srt": lambda: engine.export_srt(p, d.get("out") or os.path.join(DATA_DIR, "exports", "subtitles.srt"), speaker_labels=bool(d.get("speaker_labels"))),
                "/api/media/proxy": lambda: {"proxy": engine.make_proxy(p, d["media_id"], d.get("height",360))},
                "/api/patch/apply": lambda: {"patch": engine.apply_patch(p, d["ops"], d.get("revision"))},
                "/api/frame": lambda: engine.render_frame(p, d.get("at",0), d.get("out") or os.path.join(DATA_DIR, "exports", "frame.png")),
                "/api/ai/settings": lambda: self._ai_settings(d),
                "/api/ai/generate": lambda: {"ai": ai_mod.generate(d.get("kind","title"), d.get("topic",""), p)},
                "/api/ai/pull": lambda: {"pull": ai_mod.start_pull(d.get("model"))},
                # v0.6 复合片段：打包/解组/子时间线内编辑（一步撤销）
                "/api/clip/compound": lambda: {"compound": engine.compound_clips(p, d["ids"], d.get("name"))},
                "/api/clip/uncompound": lambda: {"uncompound": engine.uncompound_clip(p, d["id"])},
                "/api/clip/compound/edit": lambda: {"edit": compound_edit(p, d)},
                # v0.6 多机位：建组（自动波形对齐或手动偏移）/切点增删/应用/删组
                "/api/multicam/create": lambda: {"multicam": engine.create_multicam(p, d["media_ids"], offsets_s=d.get("offsets"), name=d.get("name"), align=d.get("align", True) is not False)},
                "/api/multicam/cut": lambda: {"cut": engine.multicam_cut(p, d["at"], d["angle"], group_id=d.get("group_id"))},
                "/api/multicam/cut/remove": lambda: {"cut": multicam_remove_cut(p, d)},
                "/api/multicam/apply": lambda: {"apply": engine.apply_multicam(p, group_id=d.get("group_id"), track_id=d.get("track_id", "V1"), start_s=d.get("start", 0), replace=bool(d.get("replace")), audio_angle=d.get("audio_angle"))},
                "/api/multicam/delete": lambda: {"delete": multicam_delete_group(p, d)},
                "/api/multicam/list": lambda: {"groups": engine.list_multicam(p)},
                # v0.6 模板存为用户模板（不改工程，mutating=False）
                "/api/templates/save": lambda: {"template": engine.save_template(p, d["name"], templates_dir=_templates_dir(), overwrite=bool(d.get("overwrite")), desc=str(d.get("desc") or ""))},
                # v0.6 贴纸/特效/花字/说话人着色
                "/api/sticker/add": lambda: {"sticker": engine.add_sticker(p, d["name"], start=d.get("start", 0), duration=d.get("duration", 3), track_id=d.get("track_id"), color=d.get("color"), scale=d.get("scale", 0.3), x=d.get("x"), y=d.get("y"), anim=d.get("anim", "pop"), assets_dir=_sticker_assets_dir())},
                "/api/clip/effect": lambda: {"effect": engine.apply_effect(p, d["id"], d["name"], amount=d.get("amount"), duration_s=d.get("duration_s", d.get("duration")))},
                "/api/title/preset": lambda: {"title": engine.apply_title_preset(p, d["name"], clip_id=d.get("clip_id") or d.get("id"), text=d.get("text"), start=d.get("start", 0), duration=d.get("duration", 3), anim=d.get("anim"))},
                "/api/subtitle/speaker-colors": lambda: {"speaker_colors": engine.subtitle_speaker_colors(p, palette=d.get("palette"))},
            }
            fn = routes.get(path)
            if not fn: self._json({"ok": False, "error": "接口不存在"}, 404); return
            if mutating:
                STATE["dirty"] = True
            r = fn()
            if mutating:
                phase = "persist"; persist(); phase = "committed"
                _schedule_autosave()  # 防抖兜底（本次已同步落盘）
            self._json({"ok": True, "result": r, "project": public_project(proj()),
                        "draft": draft_meta()})
        except HttpError as e:
            if mutating and snap is not None and phase == "op":
                self._tx_restore(snap)
            self._json({"ok": False, "code": e.code, "error": str(e)}, e.status)
        except engine.ConflictError as e:
            # External writer won: discard our mutation, adopt file state.
            # The 409 is reported once; the next POST works on fresh state.
            self._reload_from_disk()
            self._json({"ok": False, "conflict": True, "error": str(e)}, 409)
        except Exception as e:
            if phase in ("persist", "committed"):
                # File is the truth: persist failed (mutation discarded)
                # or response failed after commit (memory resynced).
                self._reload_from_disk()
            elif mutating and snap is not None:
                self._tx_restore(snap)
            if isinstance(e, OSError):  # A-11: no raw Errno text to the user
                if e.errno == 2:
                    msg = f"文件不存在：{e.filename or ''}，请检查路径是否正确"
                elif e.errno == 13:
                    msg = f"没有权限访问文件：{e.filename or ''}"
                else:
                    msg = f"文件操作失败（错误码 {e.errno}）：{e.filename or ''}"
                self._json({"ok": False, "error": msg},
                           404 if e.errno == 2 else 403 if e.errno == 13 else 400)
            elif isinstance(e, (ValueError, KeyError, TypeError)):
                self._json({"ok": False, "error": str(e)}, 400)
            else:
                self._json({"ok": False, "error": str(e)}, 500)
    def _export_async(self, d):
        if STATE["export"]["running"]:
            return {"export": STATE["export"]}
        params = _export_params(d)  # validate synchronously: bad preset = 400 now
        _export_kwargs(params, None)  # and unsupported engine params fail fast too
        out = d.get("out") or os.path.join(DATA_DIR, "exports", "daycut_export.mp4")
        STATE["export"] = {"running": True, "pct": 0, "result": None, "error": None,
                           "out": out, "params": params}
        p = engine.export_snapshot(proj())  # no undo history; edits during export don't corrupt it
        def run():
            try:
                kw = _export_kwargs(params, lambda pct: STATE["export"].update(pct=pct))
                r = engine.export_mp4(p, out, **kw)
                STATE["export"].update(running=False, pct=100, result=r)
            except Exception as e:
                STATE["export"].update(running=False, error=str(e),
                                       log_path=getattr(e, "log_path", None))
        threading.Thread(target=run, daemon=True).start()
        return {"export": STATE["export"]}
    def _ai_settings(self, d):
        cfg = ai_mod.update_settings(d)
        return {"ai": ai_mod.probe(cfg), "settings": ai_mod.public_config(cfg)}
    def _open(self, d):
        # A-5: no path = re-read the current project file from disk
        # (conflict banner "重新打开" must pick up external edits).
        # 外部工程不进草稿列表（draft_id=None）；打开 drafts/ 下文件则认草稿。
        path = d.get("path") or STATE["project_path"]
        project = engine.load_project(path)
        STATE["project"] = project; STATE["project_path"] = path
        base = os.path.basename(path)
        if (os.path.dirname(os.path.abspath(path)) ==
                os.path.abspath(_drafts_dir()) and base.endswith(".json")):
            STATE["draft_id"] = base[:-5]
            idx = _draft_index(); idx["current"] = STATE["draft_id"]
            _save_draft_index(idx)
        elif d.get("path"):
            STATE["draft_id"] = None
        _session_begin(); _session_touch()
        return {"info": engine.project_info(STATE["project"]),
                "draft_id": STATE["draft_id"]}

if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--port", type=int, default=8791)
    ap.add_argument("--host", default="127.0.0.1"); ap.add_argument("--project")
    a = ap.parse_args()
    if a.project:
        STATE["project_path"] = a.project
        STATE["explicit_project"] = True  # 显式工程不迁移/不劫持为草稿
    if os.path.isdir(STATE["project_path"]):
        print(f"警告：工程路径是目录（{STATE['project_path']}），打开工程时会报错，请用 --project 指定工程 JSON 文件", flush=True)
    print(f"DayCut·烛龙 v{VERSION} -> http://{a.host}:{a.port}  project={STATE['project_path']}", flush=True)
    tools = engine.tool_status()
    if tools["missing"]:
        print(f"警告：缺少 {'、'.join(tools['missing'])}。{tools['guide']}", flush=True)
    else:
        print(f"ffmpeg/ffprobe 就绪：{tools['ffmpeg_version']}", flush=True)
    def _ai_startup_probe():
        cfg, cfg_err = ai_mod.load_config()
        if cfg_err:
            print(cfg_err, flush=True)
        if cfg["enabled"] and cfg["auto_probe"]:
            st = ai_mod.probe(cfg)
            print(f"AI 本地接入：{st['message']}", flush=True)
            if st["state"] in ("unreachable", "no_models"):
                print("AI 引导：" + (ai_mod.GUIDE["install_text"] if st["state"] == "unreachable"
                                     else ai_mod.GUIDE["pull_text"]), flush=True)
    threading.Thread(target=_ai_startup_probe, daemon=True).start()
    class Server(ThreadingHTTPServer):
        daemon_threads = True
        request_queue_size = 128  # default backlog 5 resets bursts (100-conn test: 16 resets)
    Server((a.host, a.port), H).serve_forever()
