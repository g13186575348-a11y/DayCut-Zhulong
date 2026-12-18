"""DayCut·烛龙 local-AI integration (v3.2.1).

Whole-line rule implementation:
- startup auto-probe of local Ollama (http://127.0.0.1:11434)
- auto-select a text model (prefer qwen2.5:7b, avoid coder models)
- manual configuration is never overwritten by auto-detection
- settings switches (enabled / auto-probe / auto-select / cloud)
- not-found guidance: one-click install link + pull command + pull API,
  plus an OLLAMA_ORIGINS card for browser-direct (CORS) failures
- cloud API key as fallback (OpenAI-compatible endpoint)
The browser talks to DayCut's own server, which proxies Ollama, so the
normal path has no CORS problem; the origins card covers direct mode.
No third-party dependencies (urllib only).

v0.4.1: garbage upstream replies never crash with English tracebacks —
every shape is validated and reported in Chinese; reply text is
control-character cleaned and length-capped; endpoints are http/https
only; a corrupt config file is reported (never silently reset or
overwritten); pull_sync() blocks until the pull really finishes so
short-lived CLI processes cannot fake "running" and vanish.
"""
import json, math, os, re, threading, time, urllib.error, urllib.parse, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION = "3.2.1"
DEFAULT_ENDPOINT = "http://127.0.0.1:11434"
PREFERRED_MODEL = "qwen2.5:7b"

# Reply caps: title/subtitle/advice need a handful of short lines; a
# runaway model (5000 lines / 800k chars seen in deep tests) must not
# flood the GUI, the CLI stdout, or a per-line apply loop.
MAX_REPLY_CHARS = 20000
MAX_REPLY_LINES = 100
MAX_LINE_CHARS = 500
MAX_TOPIC_CHARS = 2000
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
TRUNCATED_NOTE = "（回复过长，已截断）"

DEFAULT_CONFIG = {
    "enabled": True,
    "auto_probe": True,
    "auto_select": True,
    "endpoint": DEFAULT_ENDPOINT,
    "model": "",
    "model_manual": False,
    "cloud": {"enabled": False, "endpoint": "https://api.openai.com/v1",
              "model": "gpt-4o-mini", "api_key": ""},
}

GUIDE = {
    "install_url": "https://ollama.com/download",
    "install_text": "未检测到本地 Ollama。安装后 DayCut 会自动接入：打开 ollama.com/download 下载安装（Windows/macOS/Linux 都有），装完保持 Ollama 在后台运行，再点「重新探测」。",
    "pull_command": f"ollama pull {PREFERRED_MODEL}",
    "pull_text": f"Ollama 已运行但还没有可用模型。点「一键拉取模型」或在终端运行 ollama pull {PREFERRED_MODEL}（约 4.7GB），拉完点「重新探测」。",
    "origins_title": "浏览器直连被拦截（CORS）时",
    "origins_text": ("DayCut 默认经自带服务代理访问 Ollama，一般不会遇到跨域拦截。"
                     "若你改用浏览器直连 localhost:11434 且被拦截，给 Ollama 设置环境变量 "
                     "OLLAMA_ORIGINS=* 后重启 Ollama：Windows 在 PowerShell 运行 "
                     "setx OLLAMA_ORIGINS \"*\" 后退出并重开 Ollama；macOS 运行 "
                     "launchctl setenv OLLAMA_ORIGINS \"*\" 后重开 Ollama；"
                     "Linux 在 ollama 服务环境里加 Environment=\"OLLAMA_ORIGINS=*\" 后 systemctl restart ollama。"),
    "cloud_text": "也可以在下方填云端接口与密钥作备用（OpenAI 兼容接口），本地不可用时自动切换。",
}

class AIError(ValueError):
    pass

_TYPE_ZH = {"NoneType": "空值（null）", "str": "字符串", "int": "数字",
            "float": "数字", "bool": "布尔值", "list": "数组",
            "dict": "对象", "tuple": "数组"}

def _type_zh(v):
    return _TYPE_ZH.get(type(v).__name__, type(v).__name__)

# ---- text hygiene ----------------------------------------------------
_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufeff\u202a-\u202e\u2066-\u2069]")

def clean_text(text):
    """Strip ANSI escapes and control characters (NUL, BEL, ESC, C1,
    bidi overrides…), keep \\n and \\t, normalise \\r\\n to \\n."""
    text = _ANSI_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CTRL_RE.sub("", text)

def cap_reply(text):
    """Clean + cap a model reply. Returns (text, truncated_bool)."""
    text = clean_text(text).strip()
    truncated = False
    lines = text.split("\n")
    if len(lines) > MAX_REPLY_LINES:
        lines = lines[:MAX_REPLY_LINES]
        truncated = True
    capped = []
    for line in lines:
        if len(line) > MAX_LINE_CHARS:
            line = line[:MAX_LINE_CHARS]
            truncated = True
        capped.append(line)
    text = "\n".join(capped)
    if len(text) > MAX_REPLY_CHARS:
        text = text[:MAX_REPLY_CHARS]
        truncated = True
    if truncated:
        text = text.rstrip() + "\n" + TRUNCATED_NOTE
    return text, truncated

# ---- config ----------------------------------------------------------
def config_path():
    env = os.environ.get("CANVASPR_AI_CONFIG")
    if env:
        return env
    return os.path.join(os.path.dirname(HERE), "ai_config.json")

def _config_error(path, detail):
    return (f"AI 配置文件损坏（{path}）：{detail}。已按默认配置运行，"
            f"原文件未改动，请检查或删除该文件后重试。")

def load_config():
    """Load config (BOM-tolerant). Returns (config, error_or_None).

    A corrupt file is reported in Chinese, never silently reset: the
    error rides along as cfg['_config_error'] so existing callers that
    do cfg, _ = load_config() then probe(cfg) still surface it in
    status['config_error']; save_config/public_config strip the key.
    Wrong-typed fields keep their defaults and are reported, not
    trusted (a numeric endpoint/model used to crash probe/chat)."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    path = config_path()
    if not os.path.exists(path):
        return cfg, None
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        err = _config_error(path, f"不是合法 JSON（第 {e.lineno} 行第 {e.colno} 列）")
        cfg["_config_error"] = err
        return cfg, err
    except UnicodeDecodeError:
        err = _config_error(path, "文件编码不是 UTF-8，无法解码")
        cfg["_config_error"] = err
        return cfg, err
    except OSError as e:
        err = _config_error(path, f"读取失败（{e.strerror or e}）")
        cfg["_config_error"] = err
        return cfg, err
    problems = []
    if not isinstance(data, dict):
        err = _config_error(path, f"内容应为 JSON 对象，收到{_type_zh(data)}")
        cfg["_config_error"] = err
        return cfg, err
    for k in ("enabled", "auto_probe", "auto_select", "model_manual"):
        if k in data:
            if isinstance(data[k], bool):
                cfg[k] = data[k]
            elif data[k] in (0, 1):
                cfg[k] = bool(data[k])
            else:
                problems.append(f"{k} 应为布尔值，收到{_type_zh(data[k])}")
    for k in ("endpoint", "model"):
        if k in data:
            if isinstance(data[k], str):
                cfg[k] = data[k]
            else:
                problems.append(f"{k} 应为字符串，收到{_type_zh(data[k])}")
    if "cloud" in data:
        if isinstance(data["cloud"], dict):
            for k in ("endpoint", "model", "api_key"):
                if k in data["cloud"]:
                    if isinstance(data["cloud"][k], str):
                        cfg["cloud"][k] = data["cloud"][k]
                    else:
                        problems.append(f"cloud.{k} 应为字符串，收到{_type_zh(data['cloud'][k])}")
            if "enabled" in data["cloud"]:
                v = data["cloud"]["enabled"]
                if isinstance(v, bool) or v in (0, 1):
                    cfg["cloud"]["enabled"] = bool(v)
                else:
                    problems.append(f"cloud.enabled 应为布尔值，收到{_type_zh(v)}")
        else:
            problems.append(f"cloud 应为对象，收到{_type_zh(data['cloud'])}")
    if problems:
        err = _config_error(path, "；".join(problems) + "，相关项已按默认值运行")
        cfg["_config_error"] = err
        return cfg, err
    return cfg, None

def save_config(cfg):
    path = config_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    out = {k: v for k, v in cfg.items() if not k.startswith("_")}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path

def public_config(cfg):
    """Config for API/UI: never echo the cloud key back."""
    out = {k: v for k, v in json.loads(json.dumps(cfg)).items()
           if not k.startswith("_")}
    cloud = out.get("cloud") if isinstance(out.get("cloud"), dict) else {}
    cloud["has_key"] = bool(cloud.pop("api_key", ""))
    out["cloud"] = cloud
    return out

def _cloud(cfg):
    cloud = cfg.get("cloud") if isinstance(cfg, dict) else None
    if not isinstance(cloud, dict):
        cloud = {}
    return {"enabled": bool(cloud.get("enabled")),
            "endpoint": cloud.get("endpoint") if isinstance(cloud.get("endpoint"), str) else "",
            "model": cloud.get("model") if isinstance(cloud.get("model"), str) else "",
            "api_key": cloud.get("api_key") if isinstance(cloud.get("api_key"), str) else ""}

_NON_CHAT_MARKERS = ("embed", "embedding", "rerank", "whisper", "tts",
                     "stable-diffusion", "clip", "vision-encoder")
_SIZE_RE = re.compile(r":(\d+(?:\.\d+)?)b\b", re.I)

def pick_model(models):
    """Auto-select a text model: exact qwen2.5:7b > qwen2.5 non-coder >
    qwen non-coder > any non-coder > first. Embedding/rerank/ASR-only
    models are never auto-picked for chat (they cannot answer), and
    size is scored: 7-14B is the sweet spot, >32B is penalised so a
    huge model does not win over a usable one on a desktop CPU.
    Non-string entries from a garbage /api/tags reply are ignored."""
    models = [m for m in (models or []) if isinstance(m, str) and m]
    if not models:
        return ""
    chat_models = [m for m in models
                   if not any(k in m.lower() for k in _NON_CHAT_MARKERS)]
    if chat_models:
        models = chat_models
    if PREFERRED_MODEL in models:
        return PREFERRED_MODEL
    def score(name):
        n = name.lower()
        s = 0
        if "coder" in n or "code" in n:
            s -= 50
        if n.startswith("qwen2.5"):
            s += 30
        elif n.startswith("qwen"):
            s += 20
        m = _SIZE_RE.search(n)
        if m:
            size = float(m.group(1))
            if 6 <= size <= 14:
                s += 8
            elif size > 32:
                s -= 15
            elif size < 2:
                s -= 4
        elif ":7b" in n:
            s += 5
        return s
    return max(models, key=score)

# ---- endpoint validation ---------------------------------------------
def validate_endpoint(url, label="AI 接口地址"):
    """http/https only. file://, ftp://, bare hosts, embedded spaces or
    control characters are rejected with a Chinese message instead of
    being handed to urllib (which happily reads local files)."""
    u = url.strip() if isinstance(url, str) else ""
    if not u or any(ord(c) < 0x21 or ord(c) == 0x7f for c in u):
        raise AIError(f"{label}格式不对：{url!r}。请填 http:// 或 https:// 地址，"
                      f"例如 {DEFAULT_ENDPOINT}（本地 Ollama）或 https://api.openai.com/v1（云端）。")
    try:
        parts = urllib.parse.urlsplit(u)
        port = parts.port  # raises ValueError on a garbage port
    except ValueError:
        raise AIError(f"{label}格式不对：{url}。请检查主机与端口，例如 {DEFAULT_ENDPOINT}。")
    if parts.scheme.lower() not in ("http", "https"):
        raise AIError(f"{label}只支持 http:// 或 https://，收到 {url}。"
                      f"请改成例如 {DEFAULT_ENDPOINT}（本地 Ollama）或 https://api.openai.com/v1（云端）。")
    if not parts.hostname:
        raise AIError(f"{label}缺少主机名：{url}。请填完整地址，例如 {DEFAULT_ENDPOINT}。")
    if parts.username or parts.password:
        # Credentials in the URL would echo back in status/guide text.
        raise AIError(f"{label}不应内嵌账号密码：请去掉 user:pass@ 部分，"
                      f"云端密钥填在云端设置里，例如 {DEFAULT_ENDPOINT}。")
    if parts.query or parts.fragment:
        raise AIError(f"{label}不应带查询参数或锚点：{url}。请只填服务根地址，例如 {DEFAULT_ENDPOINT}。")
    return u.rstrip("/")

def normalize_endpoint(url):
    """localhost -> 127.0.0.1 at request time (B-07, same disease as
    DayCopy B-04: Windows getaddrinfo puts ::1 first, Ollama listens
    IPv4-only, every request pays ~2s fallback). User config file is
    never rewritten; only the effective request URL changes."""
    u = str(url or "").rstrip("/")
    return re.sub(r"^(https?://)localhost(?=[:/]|$)", r"\g<1>127.0.0.1", u,
                  flags=re.I)

def _base(cfg):
    endpoint = cfg.get("endpoint") if isinstance(cfg, dict) else None
    return normalize_endpoint(validate_endpoint(endpoint, "本地 AI 接口地址"))

def _http_json(url, payload=None, timeout=5, headers=None):
    validate_endpoint(url, "AI 接口地址")
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise AIError(f"AI 接口返回过大（超过 {MAX_RESPONSE_BYTES // (1024 * 1024)}MB），已拒绝处理，请检查接口或换一个模型")
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AIError("AI 接口返回的不是合法 JSON，请确认接口地址指向 Ollama 或 OpenAI 兼容服务")

# Probe cache: GUI status polling + chat() each used to hit /api/tags
# (1.5s timeout when Ollama is down, paid on every poll). Cache the
# status briefly, keyed by everything that changes its meaning --
# endpoint, manual model, switches -- so a manual configuration change
# is never served a stale auto-detected answer. Settings/pull/chat
# failure invalidate explicitly.
_PROBE_CACHE = {"key": None, "at": 0.0, "status": None}
_PROBE_TTL_S = 5.0
_PROBE_LOCK = threading.Lock()

def _probe_cache_key(cfg):
    cloud = _cloud(cfg)
    return (str(cfg.get("endpoint") or ""), _cfg_model(cfg),
            bool(cfg.get("model_manual")), bool(cfg.get("enabled")),
            bool(cfg.get("auto_select")), cloud["enabled"],
            bool(cloud["api_key"]), cfg.get("_config_error"))

def _invalidate_probe_cache():
    with _PROBE_LOCK:
        _PROBE_CACHE.update(key=None, at=0.0, status=None)

def _cfg_model(cfg):
    model = cfg.get("model") if isinstance(cfg, dict) else None
    return model if isinstance(model, str) else ""

def probe(cfg=None, persist=True, timeout=1.5, use_cache=True):
    """Probe Ollama, auto-select model (unless manual), return status.
    Garbage replies land in state='bad_response' with a Chinese
    message; a bad endpoint in state='bad_endpoint'; neither crashes.
    Results are cached for a few seconds (see _PROBE_CACHE); the
    returned dict is a copy so callers cannot poison the cache."""
    if cfg is not None and not isinstance(cfg, dict):
        raise AIError(f"AI 配置应为对象，收到{_type_zh(cfg)}")
    cfg, cfg_err = (cfg, cfg.get("_config_error")) if cfg is not None else load_config()
    cache_key = _probe_cache_key(cfg)
    if use_cache:
        with _PROBE_LOCK:
            if (_PROBE_CACHE["key"] == cache_key
                    and time.time() - _PROBE_CACHE["at"] < _PROBE_TTL_S
                    and _PROBE_CACHE["status"] is not None):
                return json.loads(json.dumps(_PROBE_CACHE["status"]))
    status = _probe_uncached(cfg, cfg_err, persist=persist, timeout=timeout)
    if use_cache:
        with _PROBE_LOCK:
            _PROBE_CACHE.update(
                key=_probe_cache_key(cfg), at=time.time(),
                status=json.loads(json.dumps(status)))
    return status

def _probe_uncached(cfg, cfg_err, persist=True, timeout=1.5):
    cloud = _cloud(cfg)
    try:
        endpoint = _base(cfg)
        endpoint_err = None
    except AIError as e:
        endpoint = str(cfg.get("endpoint") or "")
        endpoint_err = str(e)
    status = {"enabled": bool(cfg.get("enabled")), "endpoint": endpoint,
              "model": _cfg_model(cfg), "model_manual": bool(cfg.get("model_manual")),
              "models": [], "state": "off", "message": "", "guide": None,
              "config_error": cfg_err, "cloud_enabled": cloud["enabled"],
              "cloud_has_key": bool(cloud["api_key"])}
    if not cfg.get("enabled"):
        status["message"] = "AI 已关闭（设置里可重新开启）"
        return status
    if endpoint_err:
        status["state"] = "bad_endpoint"
        status["message"] = endpoint_err
        return status
    try:
        data = _http_json(endpoint + "/api/tags", timeout=timeout)
    except AIError as e:
        status["state"] = "bad_response"
        status["message"] = str(e)
        status["guide"] = GUIDE
        return status
    except Exception:
        status["state"] = "unreachable"
        status["message"] = "未检测到本地 Ollama（连不上 " + endpoint + "）"
        status["guide"] = GUIDE
        return status
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        status["state"] = "bad_response"
        status["message"] = ("Ollama 接口返回格式不对：/api/tags 应返回含 models 数组的对象，"
                             f"收到{_type_zh(data)}。请确认接口地址指向 Ollama 服务")
        status["guide"] = GUIDE
        return status
    models = []
    for m in data["models"]:
        if isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"].strip():
            models.append(clean_text(m["name"]).strip())
    if data["models"] and not models:
        status["state"] = "bad_response"
        status["message"] = ("Ollama 模型列表格式不对：每项的 name 应为字符串，"
                             "请确认接口地址指向 Ollama 服务或升级 Ollama 后重试")
        status["guide"] = GUIDE
        return status
    status["models"] = models
    if not models:
        status["state"] = "no_models"
        status["message"] = "Ollama 已运行，但还没有模型"
        status["guide"] = GUIDE
        return status
    if cfg.get("model_manual") and _cfg_model(cfg):
        # Manual configuration is never overwritten by auto-detection.
        status["model"] = _cfg_model(cfg)
        status["state"] = "on" if status["model"] in models else "model_missing"
        status["message"] = (f"本地模型已连接：{status['model']}（手动配置）" if status["state"] == "on"
                             else f"手动配置的模型 {status['model']} 本机未安装，请拉取或改选已装模型")
        if status["state"] == "model_missing":
            status["guide"] = GUIDE
        return status
    if cfg.get("auto_select"):
        picked = pick_model(models)
        if picked and picked != _cfg_model(cfg):
            cfg["model"] = picked
            if persist:
                try:
                    save_config(cfg)
                except OSError:
                    pass
        status["model"] = _cfg_model(cfg)
    status["state"] = "on" if status["model"] in models else "no_models"
    status["message"] = (f"本地模型已连接：{status['model']}（自动接入）" if status["state"] == "on"
                         else "Ollama 已运行，但还没有可用模型")
    if status["state"] != "on":
        status["guide"] = GUIDE
    return status

def _patch_bool(patch, key, label):
    v = patch[key]
    if isinstance(v, bool) or v in (0, 1):
        return bool(v)
    raise AIError(f"AI 设置 {label} 应为布尔值（开/关），收到{_type_zh(v)}")

def update_settings(patch):
    """Apply user settings. Setting a model marks it manual (auto-probe
    will not overwrite it); clearing the model returns to auto-select.
    A corrupt existing config is never overwritten: fix/delete it
    first. Endpoints must be http/https."""
    if not isinstance(patch, dict):
        raise AIError(f"AI 设置应为对象，收到{_type_zh(patch)}")
    cfg, cfg_err = load_config()
    if cfg_err:
        raise AIError(cfg_err + "（为避免覆盖原文件，本次设置未保存）")
    for k in ("enabled", "auto_probe", "auto_select"):
        if k in patch:
            cfg[k] = _patch_bool(patch, k, k)
    if "endpoint" in patch:
        if patch["endpoint"] in (None, ""):
            cfg["endpoint"] = DEFAULT_ENDPOINT  # explicit reset to local
        else:
            cfg["endpoint"] = validate_endpoint(patch["endpoint"], "本地 AI 接口地址")
    if "model" in patch:
        if patch["model"] is not None and not isinstance(patch["model"], str):
            raise AIError(f"模型名应为字符串，收到{_type_zh(patch['model'])}")
        model = clean_text(patch["model"] or "").strip()
        if len(model) > 200 or any(ord(c) < 0x21 for c in model):
            raise AIError(f"模型名格式不对：{model!r}，例如 {PREFERRED_MODEL}")
        cfg["model"] = model
        cfg["model_manual"] = bool(model)
    cloud = patch.get("cloud") or {}
    if not isinstance(cloud, dict):
        raise AIError(f"AI 云端设置应为对象，收到{_type_zh(cloud)}")
    if "enabled" in cloud:
        cfg["cloud"]["enabled"] = _patch_bool(cloud, "enabled", "cloud.enabled")
    if "endpoint" in cloud:
        if cloud["endpoint"] in (None, ""):
            cfg["cloud"]["endpoint"] = DEFAULT_CONFIG["cloud"]["endpoint"]
        else:
            cfg["cloud"]["endpoint"] = validate_endpoint(cloud["endpoint"], "云端 AI 接口地址")
    for k, label in (("model", "云端模型名"), ("api_key", "云端密钥")):
        if k in cloud and cloud[k] is not None:
            if not isinstance(cloud[k], str):
                raise AIError(f"{label}应为字符串，收到{_type_zh(cloud[k])}")
            value = cloud[k].strip()
            if any(ord(c) < 0x21 or ord(c) == 0x7f for c in value):
                raise AIError(f"{label}含空格或控制字符，请检查后重填")
            cfg["cloud"][k] = value  # "" explicitly clears (incl. the key)
    save_config(cfg)
    _invalidate_probe_cache()
    return cfg

def _extract_content(data, via):
    """Pull message.content out of an Ollama / OpenAI reply, validating
    every layer. Garbage shapes raise a Chinese AIError, not a crash."""
    where = "本地模型" if via == "ollama" else "云端模型"
    if not isinstance(data, dict):
        raise AIError(f"{where}返回格式不对：应为 JSON 对象，收到{_type_zh(data)}，请重试或换一个模型")
    if via == "ollama":
        message = data.get("message")
    else:
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise AIError(f"{where}返回格式不对：choices 应为非空数组，请重试或检查云端接口")
        message = choices[0].get("message")
    if not isinstance(message, dict):
        raise AIError(f"{where}返回格式不对：message 应为对象，收到{_type_zh(message)}，请重试或换一个模型")
    content = message.get("content")
    if not isinstance(content, str):
        raise AIError(f"{where}返回格式不对：回复内容应为字符串，收到{_type_zh(content)}，请重试或换一个模型")
    return content

def chat(messages, cfg=None, timeout=120):
    """One real chat round-trip. Local Ollama first; cloud fallback when
    configured. Returns {text, model, via, elapsed_ms, truncated} with
    text control-cleaned and length-capped."""
    if cfg is not None and not isinstance(cfg, dict):
        raise AIError(f"AI 配置应为对象，收到{_type_zh(cfg)}")
    cfg, cfg_err = (cfg, cfg.get("_config_error")) if cfg is not None else load_config()
    if cfg_err:
        raise AIError(cfg_err)
    if not cfg.get("enabled"):
        raise AIError("AI 已关闭，请先在 AI 设置里开启")
    st = probe(cfg)
    if st["state"] == "on":
        t0 = time.time()
        data = None
        for attempt in (0, 1):
            try:
                data = _http_json(_base(cfg) + "/api/chat",
                                  {"model": st["model"], "messages": messages, "stream": False},
                                  timeout=timeout)
                break
            except urllib.error.HTTPError as e:
                body = clean_text(e.read().decode("utf-8", "ignore"))[:300]
                # 502/503/504 = Ollama still loading the model: one retry.
                if attempt == 0 and e.code in (502, 503, 504):
                    time.sleep(0.6)
                    continue
                _invalidate_probe_cache()
                raise AIError(f"本地模型请求失败（HTTP {e.code}）：{body}。若提示模型不存在，请先拉取模型：{GUIDE['pull_command']}")
            except AIError:
                raise
            except Exception as e:
                if attempt == 0:
                    time.sleep(0.6)  # transient reset/refused: retry once
                    continue
                _invalidate_probe_cache()
                raise AIError(f"本地模型请求失败：{e}。请确认 Ollama 正在运行，或在设置里配置云端备用。")
        text, truncated = cap_reply(_extract_content(data, "ollama"))
        if not text:
            raise AIError("本地模型返回了空回复，请重试或换一个模型")
        return {"text": text, "model": st["model"], "via": "ollama",
                "truncated": truncated,
                "elapsed_ms": int((time.time() - t0) * 1000)}
    cloud = _cloud(cfg)
    if cloud["enabled"] and cloud["api_key"]:
        t0 = time.time()
        try:
            endpoint = validate_endpoint(cloud["endpoint"], "云端 AI 接口地址")
            data = _http_json(endpoint + "/chat/completions",
                              {"model": cloud["model"], "messages": messages},
                              timeout=timeout,
                              headers={"Authorization": "Bearer " + cloud["api_key"]})
        except AIError as e:
            raise AIError(f"本地不可用（{st['message']}），云端备用也不可用：{e}")
        except Exception as e:
            raise AIError(f"本地不可用（{st['message']}），云端备用请求也失败：{e}")
        text, truncated = cap_reply(_extract_content(data, "cloud"))
        if not text:
            raise AIError("云端模型返回了空回复")
        return {"text": text, "model": cloud["model"], "via": "cloud",
                "truncated": truncated,
                "elapsed_ms": int((time.time() - t0) * 1000)}
    if st["state"] == "unreachable":
        raise AIError(st["message"] + "。" + GUIDE["install_text"])
    if st["state"] in ("bad_endpoint", "bad_response"):
        raise AIError(st["message"])
    raise AIError(st["message"] + "。" + GUIDE["pull_text"])

# ---- one-click model pull --------------------------------------------
# GUI server is long-lived, so start_pull's daemon thread is fine
# there. The CLI process exits immediately, which used to kill the
# thread after reporting running=true — the pull never even reached
# Ollama. CLI therefore uses pull_sync(), which blocks until the pull
# really completes (or fails) and only then reports.
_pull = {"running": False, "model": "", "status": "", "error": None,
         "done": False, "completed": None, "total": None, "pct": None}
_PULL_LOCK = threading.Lock()

def pull_status():
    return dict(_pull)

def _pull_model_name(model):
    if model is None or model == "":
        return PREFERRED_MODEL
    if not isinstance(model, str):
        raise AIError(f"模型名应为字符串，收到{_type_zh(model)}")
    model = clean_text(model).strip()
    if not model or any(ord(c) < 0x21 for c in model):
        raise AIError(f"模型名格式不对：{model!r}，例如 {PREFERRED_MODEL}")
    return model

def _do_pull(model, cfg, timeout=3600, progress_cb=None):
    """Stream /api/pull to completion. Updates _pull; raises AIError
    (Chinese) on failure. Returns the final pull status dict."""
    url = _base(cfg) + "/api/pull"  # validates http/https first
    _pull.update(running=True, model=model, status="开始拉取", error=None,
                 done=False, completed=None, total=None, pct=None)
    try:
        req = urllib.request.Request(url, data=json.dumps({"model": model}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                try:
                    d = json.loads(raw.decode("utf-8"))
                except Exception:
                    continue
                if not isinstance(d, dict):
                    continue
                if d.get("error"):
                    raise AIError(clean_text(str(d["error"]))[:300])
                status = d.get("status")
                changed = False
                if isinstance(status, str) and status:
                    _pull["status"] = clean_text(status)[:200]
                    changed = True
                completed, total = d.get("completed"), d.get("total")
                if isinstance(completed, (int, float)) and \
                        isinstance(total, (int, float)) and total > 0:
                    _pull.update(completed=int(completed), total=int(total),
                                 pct=round(100.0 * completed / total, 1))
                    changed = True
                if changed and progress_cb:
                    progress_cb(dict(_pull))
        _pull.update(running=False, done=True, status="拉取完成", pct=100.0)
        _invalidate_probe_cache()
        probe(use_cache=False)  # auto-select the freshly pulled model
        return pull_status()
    except AIError as e:
        _pull.update(running=False, done=False,
                     error=f"拉取模型失败：{e}。也可以在终端手动运行：ollama pull {model}")
        raise AIError(_pull["error"])
    except Exception as e:
        _pull.update(running=False, done=False,
                     error=f"拉取模型失败：{e}。也可以在终端手动运行：ollama pull {model}")
        raise AIError(_pull["error"])

def pull_sync(model=None, timeout=3600, progress_cb=None):
    """Synchronous pull for short-lived processes (CLI): returns only
    after the pull finished; raises AIError on failure. Never reports
    a running state that dies with the process."""
    if not (isinstance(timeout, (int, float)) and math.isfinite(timeout) and timeout > 0):
        raise AIError("拉取超时参数须为正数秒")
    cfg, cfg_err = load_config()
    if cfg_err:
        raise AIError(cfg_err)
    with _PULL_LOCK:
        if _pull["running"]:
            raise AIError(f"已有模型正在拉取（{_pull['model']}），请等它完成后再试")
        _pull.update(running=True, model=_pull_model_name(model),
                     status="开始拉取", error=None, done=False)
    return _do_pull(_pull_model_name(model), cfg, timeout=timeout,
                    progress_cb=progress_cb)

def start_pull(model=None):
    """Background pull for the long-lived GUI server. Endpoint/config
    problems raise immediately instead of dying inside the thread."""
    cfg, cfg_err = load_config()
    if cfg_err:
        raise AIError(cfg_err)
    model = _pull_model_name(model)
    _base(cfg)  # validate now, in the caller's thread
    with _PULL_LOCK:  # claim atomically: two GUI clicks, one pull
        if _pull["running"]:
            return pull_status()
        _pull.update(running=True, model=model, status="开始拉取",
                     error=None, done=False, completed=None,
                     total=None, pct=None)
    def run():
        try:
            _do_pull(model, cfg)
        except AIError:
            pass  # _do_pull already recorded the error in _pull
    threading.Thread(target=run, daemon=True).start()
    return pull_status()

# ---- real AI features for editing ----
def _project_brief(p):
    if not isinstance(p, dict) or not p:
        return "（暂无工程信息）"
    clips = []
    tracks = p.get("tracks") if isinstance(p.get("tracks"), list) else []
    for t in tracks:
        if not isinstance(t, dict):
            continue
        track_clips = t.get("clips") if isinstance(t.get("clips"), list) else []
        for c in track_clips:
            if not isinstance(c, dict):
                continue
            label = c.get("text") or c.get("media_id") or c.get("id") or "片段"
            start = c.get("start", 0)
            if not isinstance(start, (int, float)) or not math.isfinite(start):
                start = 0
            clips.append(f"{clean_text(str(t.get('id', '?')))}轨「{clean_text(str(label))[:24]}」@{start}s")
    name = clean_text(str(p.get("name") or "未命名"))[:60]
    return (f"工程名《{name}》，画幅 {p.get('width')}x{p.get('height')}，"
            f"片段：{'；'.join(clips[:20]) if clips else '（空时间线）'}")

PROMPTS = {
    "title": ("你是短视频标题文案助手。根据主题和工程信息，写 5 个中文标题文案，"
              "每行一个，不要编号，不要解释，单个不超过 18 个字。"),
    "subtitle": ("你是视频字幕文案助手。根据主题写 6 条中文口播字幕，每行一条，"
                 "不要编号，不要解释，单条不超过 20 个字，口语化、连贯。"),
    "advice": ("你是视频剪辑顾问。根据工程信息和用户需求，给出具体的剪辑建议："
               "节奏、转场、字幕、标题、音频各一条，用中文分点列出，每条一句话，可直接执行。"),
}

def generate(kind, topic="", project=None):
    if kind not in PROMPTS:
        raise AIError(f"未知 AI 功能: {kind}（可选 title/subtitle/advice）")
    if topic is None:
        topic = ""
    if not isinstance(topic, str):
        raise AIError(f"主题应为字符串，收到{_type_zh(topic)}")
    topic = clean_text(topic).strip()[:MAX_TOPIC_CHARS]
    user = f"主题/需求：{topic or '（未填，按工程内容发挥）'}\n{_project_brief(project)}"
    r = chat([{"role": "system", "content": PROMPTS[kind]},
              {"role": "user", "content": user}])
    lines = []
    for raw in r["text"].splitlines():
        line = clean_text(raw).strip(" -·0123456789.、\t")
        if line and line != TRUNCATED_NOTE:
            lines.append(line[:MAX_LINE_CHARS])
        if len(lines) >= MAX_REPLY_LINES:
            break
    out = {"kind": kind, "text": r["text"], "lines": lines,
           "model": r["model"], "via": r["via"], "elapsed_ms": r["elapsed_ms"],
           "truncated": bool(r.get("truncated"))}
    if out["truncated"]:
        out["notice"] = (f"模型回复过长，已截断到最多 {MAX_REPLY_LINES} 行 / "
                         f"{MAX_REPLY_CHARS} 字")
    return out


def model_ranking(models):
    """v1.2.1: explainable local-model preference order (best first)."""
    scored = []
    for m in models or []:
        name = str(m.get("name") or m) if isinstance(m, dict) else str(m)
        score = 0
        low = name.lower()
        if "qwen" in low: score += 40
        if "7b" in low or "8b" in low: score += 20
        if "instruct" in low or "chat" in low: score += 10
        if "embed" in low: score -= 100
        scored.append({"model": name, "score": score})
    return sorted(scored, key=lambda x: -x["score"])
