#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
千问字幕识别 —— DaVinci Resolve 脚本插件（纯标准库，无需安装依赖）

流程：渲染当前时间线音频 → 识别（带字级时间戳）→ 按标点 / 字数 / 停顿切成字幕 → 写 SRT → 导入媒体池（字幕轨需手动拖一下，API 不支持指定起点）
识别引擎：
  · 本地 Qwen3-ASR（默认，免费、离线、Apple Silicon 上 MLX 运行，装在 ~/.local/share/qwen-asr-resolve/venv）
  · 云端 qwen3-asr-flash-filetrans（需要 API Key，音频会上传到阿里云）

菜单位置：工作区 → 脚本 → 千问字幕识别
API Key：首次运行弹窗输入，保存在 ~/.config/qwen-asr-resolve/config.json（权限 600）；
         也可用环境变量 DASHSCOPE_API_KEY。
纠错词表：~/.config/qwen-asr-resolve/replacements.txt，每行「错词=正词」，识别后自动替换。
"""
import glob
import json
import subprocess
import shutil
import os
import re
import ssl
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid

MODEL = "qwen3-asr-flash-filetrans"
REGIONS = [
    ("中国（北京）", "https://dashscope.aliyuncs.com"),
    ("国际（新加坡）", "https://dashscope-intl.aliyuncs.com"),
]
LANGS = [("自动检测", ""), ("中文", "zh"), ("英文", "en"), ("日文", "ja"), ("韩文", "ko")]

CONF_DIR = os.path.expanduser("~/.config/qwen-asr-resolve")
CONF_FILE = os.path.join(CONF_DIR, "config.json")
REPL_FILE = os.path.join(CONF_DIR, "replacements.txt")
OUT_DIR = os.path.expanduser("~/Movies/千问字幕")

# 外部运行时（达芬奇内部不执行 Python，见 README）需要能 import DaVinciResolveScript
_API = "/Library/Application Support/Blackmagic Design/DaVinci Resolve/Developer/Scripting/Modules"
if os.path.isdir(_API) and _API not in sys.path:
    sys.path.append(_API)

STRONG = "。！？!?；;…"
WEAK = "，,、：:"
ALL_PUNCT = STRONG + WEAK + "“”\"'‘’（）()《》—-·.~"


# ───────────────────────── 配置 ─────────────────────────
def load_conf():
    try:
        with open(CONF_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_conf(conf):
    os.makedirs(CONF_DIR, exist_ok=True)
    with open(CONF_FILE, "w", encoding="utf-8") as f:
        json.dump(conf, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(CONF_FILE, 0o600)
    except Exception:
        pass


# ───────────────────────── 网络 ─────────────────────────
def _ssl_ctx():
    for cafile in ("/etc/ssl/cert.pem", "/private/etc/ssl/cert.pem"):
        if os.path.exists(cafile):
            try:
                return ssl.create_default_context(cafile=cafile)
            except Exception:
                pass
    return ssl.create_default_context()


CTX = _ssl_ctx()


def http(method, url, headers=None, data=None, timeout=120):
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def http_json(method, url, key, body=None, extra=None):
    h = {"Authorization": "Bearer " + key}
    if body is not None:
        h["Content-Type"] = "application/json"
    h.update(extra or {})
    data = json.dumps(body).encode("utf-8") if body is not None else None
    code, raw = http(method, url, h, data)
    try:
        js = json.loads(raw.decode("utf-8"))
    except Exception:
        js = {"raw": raw[:500].decode("utf-8", "replace")}
    if code >= 400:
        msg = js.get("message") or js.get("raw") or str(js)
        if code == 401:
            msg += "（API Key 无效，或 Key 与所选地域不匹配）"
        raise RuntimeError("HTTP %d：%s" % (code, msg))
    return js


def upload_temp(base, key, path, log):
    """本地文件 → 百炼临时 OSS，返回 oss:// 地址（48 小时有效）。"""
    js = http_json("GET", "%s/api/v1/uploads?action=getPolicy&model=%s" % (base, MODEL), key)
    p = js.get("data") or {}
    need = ("upload_host", "upload_dir", "oss_access_key_id", "signature", "policy")
    if not all(k in p for k in need):
        raise RuntimeError("获取上传凭证失败：" + json.dumps(js, ensure_ascii=False)[:300])
    ext = os.path.splitext(path)[1] or ".mp3"
    objkey = "%s/%s%s" % (p["upload_dir"], uuid.uuid4().hex, ext)
    boundary = "----qwen" + uuid.uuid4().hex
    fields = [
        ("OSSAccessKeyId", p["oss_access_key_id"]),
        ("Signature", p["signature"]),
        ("policy", p["policy"]),
        ("x-oss-object-acl", p.get("x_oss_object_acl", "private")),
        ("x-oss-forbid-overwrite", p.get("x_oss_forbid_overwrite", "true")),
        ("key", objkey),
        ("success_action_status", "200"),
    ]
    buf = bytearray()
    for k, v in fields:
        buf += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode()
    buf += ("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n" % (boundary, os.path.basename(objkey))).encode()
    with open(path, "rb") as f:
        buf += f.read()
    buf += ("\r\n--%s--\r\n" % boundary).encode()
    log("上传音频（%.1f MB）…" % (len(buf) / 1048576.0))
    host = p["upload_host"]
    if not host.startswith("http"):
        host = "https://" + host
    code, raw = http("POST", host, {"Content-Type": "multipart/form-data; boundary=" + boundary},
                     bytes(buf), timeout=600)
    if code >= 300:
        raise RuntimeError("上传失败 HTTP %d：%s" % (code, raw[:300].decode("utf-8", "replace")))
    return "oss://" + objkey


def transcribe(base, key, file_url, language, log):
    oss = {"X-DashScope-OssResourceResolve": "enable"}
    params = {"channel_id": [0], "enable_itn": False, "enable_words": True}
    if language:
        params["language"] = language
    body = {"model": MODEL, "input": {"file_url": file_url}, "parameters": params}
    js = http_json("POST", base + "/api/v1/services/audio/asr/transcription", key, body,
                   dict(oss, **{"X-DashScope-Async": "enable"}))
    tid = (js.get("output") or {}).get("task_id")
    if not tid:
        raise RuntimeError("提交识别任务失败：" + json.dumps(js, ensure_ascii=False)[:300])
    log("识别中…")
    t0 = time.time()
    while True:
        time.sleep(3)
        js = http_json("GET", "%s/api/v1/tasks/%s" % (base, tid), key, None, oss)
        out = js.get("output") or {}
        st = out.get("task_status")
        if st == "SUCCEEDED":
            url = (out.get("result") or {}).get("transcription_url")
            if not url:
                raise RuntimeError("任务成功但没有结果地址：" + json.dumps(js, ensure_ascii=False)[:300])
            code, raw = http("GET", url)
            if code >= 300:
                raise RuntimeError("下载识别结果失败 HTTP %d" % code)
            return json.loads(raw.decode("utf-8"))
        if st in ("FAILED", "UNKNOWN"):
            raise RuntimeError("识别失败：%s %s" % (out.get("code", ""), out.get("message", "")))
        if time.time() - t0 > 3600:
            raise RuntimeError("识别超时（>1 小时）")
        log("识别中…（%s，已 %d 秒）" % (st, time.time() - t0))



# ───────────────────────── 本地引擎（Qwen3-ASR · MLX） ─────────────────────────
VENV_DIR = os.path.expanduser("~/.local/share/qwen-asr-resolve/venv")
LOCAL_CLI = os.path.join(VENV_DIR, "bin", "mlx-qwen3-asr")
LOCAL_MODELS = [("本地 千问3-ASR 1.7B（准，推荐）", "Qwen/Qwen3-ASR-1.7B"),
                ("本地 千问3-ASR 0.6B（更快）", "Qwen/Qwen3-ASR-0.6B")]
LOCAL_LANG = {"zh": "Chinese", "en": "English", "ja": "Japanese", "ko": "Korean"}


def local_available():
    return os.path.exists(LOCAL_CLI)


def local_to_result(j):
    """mlx-qwen3-asr 的输出（逐字时间戳 + 带标点的分段文本）→ 云端同款结构。"""
    segs = j.get("segments") or []
    si = 0
    sentences = []
    for ch in j.get("chunks") or []:
        words = []
        skip = 0
        for c in ch.get("text", ""):
            if skip > 0:
                skip -= 1
                continue
            if not c.isalnum():  # 标点 / 空格：挂到前一个字上
                if words and not c.isspace():
                    words[-1]["punctuation"] += c
                continue
            hit = None
            for k in range(si, min(si + 4, len(segs))):  # 容错：向后看几个
                if segs[k]["text"].strip().lower().startswith(c.lower()):
                    hit = k
                    break
            if hit is None:
                continue
            sg = segs[hit]
            si = hit + 1
            skip = max(0, len(sg["text"].strip()) - 1)
            words.append({"begin_time": int(sg["start"] * 1000), "end_time": int(sg["end"] * 1000),
                          "text": sg["text"].strip(), "punctuation": ""})
        if words:
            sentences.append({"begin_time": words[0]["begin_time"], "end_time": words[-1]["end_time"],
                              "text": ch.get("text", ""), "words": words})
    return {"transcripts": [{"channel_id": 0, "sentences": sentences}]}


LOCAL_PY = os.path.join(VENV_DIR, "bin", "python")
LOCAL_WORKER = os.path.expanduser("~/.local/share/qwen-asr-resolve/asr_worker.py")


def _tc(sec):
    sec = int(sec)
    return "%02d:%02d" % (sec // 60, sec % 60)


def local_transcribe(audio, model, context, language, rep):
    """本地识别：步骤 2 = 转格式，步骤 3 = 逐段识别（每段完成就把文字推到界面）。"""
    if not (os.path.exists(LOCAL_PY) and os.path.exists(LOCAL_WORKER)):
        raise RuntimeError("本地识别环境没装好（缺 %s 或 %s）。请重新运行 install.sh，或改用云端引擎。"
                           % (LOCAL_PY, LOCAL_WORKER))
    work = tempfile.mkdtemp(prefix="qwen_local_")
    try:
        wav = os.path.join(work, "a.wav")
        rep.step(2, "running", "afconvert → 16kHz 单声道 WAV")
        r = subprocess.run(["afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", audio, wav],
                           capture_output=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise RuntimeError("音频转换失败：" + r.stderr[-300:])
        rep.file("wav", wav)
        rep.step(2, "done", "%.1f MB" % (os.path.getsize(wav) / 1048576.0))

        out_json = os.path.join(work, "result.json")
        cmd = [LOCAL_PY, LOCAL_WORKER, wav, "--model", model, "--out", out_json]
        if context.strip():
            cmd += ["--context", context.strip()]
        if LOCAL_LANG.get(language):
            cmd += ["--language", LOCAL_LANG[language]]
        errf = open(os.path.join(work, "stderr.txt"), "w")
        rep.step(3, "running", "加载模型…")
        rep.log("启动本地识别：%s" % model)
        env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1", LC_ALL="en_US.UTF-8",
                   LANG="en_US.UTF-8")
        if os.path.exists("/etc/ssl/cert.pem") and "SSL_CERT_FILE" not in env:
            env["SSL_CERT_FILE"] = "/etc/ssl/cert.pem"  # python.org 的 Python 没带根证书
        if load_conf().get("hf_endpoint"):  # 国内网络访问不了 huggingface.co 时，安装器会写入镜像地址
            env["HF_ENDPOINT"] = load_conf()["hf_endpoint"]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, bufsize=1, env=env,
                                encoding="utf-8", errors="replace")
        rep.proc = proc
        total = 0
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except Exception:
                continue
            e = ev.get("event")
            if e == "loading_model":
                rep.log("加载模型…（首次运行要下载约 4GB，请耐心等）")
            elif e == "model_ready":
                rep.log("模型就绪")
            elif e == "chunks":
                total = ev["total"]
                rep.log("音频 %s，分成 %d 段识别" % (_tc(ev["duration"]), total))
                rep.progress(0.0, "0/%d 段" % total)
            elif e == "chunk_start":
                rep.step(3, "running", "第 %d/%d 段（%s 起）" % (ev["i"], ev["total"], _tc(ev["offset"])))
            elif e == "chunk_done":
                rep.log("第 %d/%d 段完成（%.1f 秒）" % (ev["i"], ev["total"], ev.get("sec", 0)))
                rep.preview("[%s] %s" % (_tc(ev["offset"]), ev.get("text", "")))
                rep.progress(ev["i"] / float(ev["total"]), "%d/%d 段" % (ev["i"], ev["total"]))
            elif e == "error":
                raise RuntimeError("识别出错：" + ev.get("message", ""))
        proc.wait()
        rep.proc = None
        if rep.cancelled:
            raise RuntimeError("已停止")
        if proc.returncode != 0 or not os.path.exists(out_json):
            errf.flush()
            tail = open(os.path.join(work, "stderr.txt"), encoding="utf-8", errors="replace").read()[-500:]
            raise RuntimeError("本地识别失败：" + tail)
        with open(out_json, "r", encoding="utf-8") as f:
            raw = json.load(f)
        rep.step(3, "done", "%d 段" % total)
        return raw, local_to_result(raw)
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ───────────────────────── 字幕切分 ─────────────────────────
def _join(tokens):
    """把词 / 字拼成文本；拉丁词之间补空格。"""
    out = ""
    prev_len = 0
    for t in tokens:
        s = t["text"]
        # 中文是逐字 token（长度 1），英文是整词；两边至少一个是整词才补空格，避免 "P7" 变 "P 7"
        if out and re.match(r"[A-Za-z0-9]", out[-1]) and re.match(r"[A-Za-z0-9]", s[:1]) \
                and (len(s) > 1 or prev_len > 1):
            out += " "
        prev_len = len(s)
        out += s + t.get("punct", "")
    return out


def build_cues(result, max_chars=16, strip_punct=True, gap_ms=600):
    """识别结果 → [(start_s, end_s, text)]。"""
    cues = []
    min_len = max(3, int(max_chars * 0.3))
    for tr in result.get("transcripts", []):
        for sent in tr.get("sentences", []):
            words = sent.get("words") or []
            if not words:  # 没有字级时间戳：句内按字数均分
                text = sent.get("text", "")
                b, e = sent["begin_time"], sent["end_time"]
                parts = [text[i:i + max_chars] for i in range(0, len(text), max_chars)] or [""]
                step = (e - b) / float(len(parts))
                for i, ptxt in enumerate(parts):
                    cues.append((int(b + i * step), int(b + (i + 1) * step), ptxt))
                continue
            toks = [{"text": w.get("text", ""), "punct": w.get("punctuation", "") or "",
                     "b": w["begin_time"], "e": w["end_time"]} for w in words]
            cur = []
            for i, t in enumerate(toks):
                cur.append(t)
                n = sum(len(x["text"]) for x in cur)
                nxt = toks[i + 1] if i + 1 < len(toks) else None
                latin_join = (nxt is not None and not t["punct"] and t["text"][-1:].isascii()
                              and t["text"][-1:].isalnum() and nxt["text"][:1].isascii()
                              and nxt["text"][:1].isalnum())
                cut = bool(
                    t["punct"] and t["punct"][-1] in STRONG
                    or (t["punct"] and t["punct"][-1] in WEAK and n >= min_len)
                    or (nxt is not None and nxt["b"] - t["e"] > gap_ms and n >= 3)
                    or nxt is None
                )
                if not cut and n >= max_chars and not (latin_join and n < max_chars + 6):
                    # 到字数上限：回头找最近的明显停顿处断开，找不到再硬切
                    best, acc = None, 0
                    for k in range(len(cur) - 1):
                        acc += len(cur[k]["text"])
                        if acc < min_len:
                            continue
                        g = cur[k + 1]["b"] - cur[k]["e"]
                        if g >= 120 and (best is None or g >= best[1]):
                            best = (k, g)
                    if best:
                        cues.append((cur[0]["b"], cur[best[0]]["e"], _text(cur[:best[0] + 1], strip_punct)))
                        cur = cur[best[0] + 1:]
                        continue
                    cut = n >= max_chars + 4  # 没有停顿可断：多等几个字，争取等到标点
                if cut:
                    cues.append((cur[0]["b"], cur[-1]["e"], _text(cur, strip_punct)))
                    cur = []
    # 太短的片段并入前一条
    merged = []
    for b, e, txt in cues:
        if merged and len(txt) <= 2 and b - merged[-1][1] < 400 \
                and len(merged[-1][2]) + len(txt) <= max_chars + 2:
            pb, pe, ptxt = merged[-1]
            merged[-1] = (pb, e, ptxt + txt)
        else:
            merged.append((b, e, txt))
    out = []
    for i, (b, e, txt) in enumerate(merged):
        txt = txt.strip()
        if not txt:
            continue
        nb = merged[i + 1][0] if i + 1 < len(merged) else None
        end = e + 100
        if nb is not None:
            end = min(end, nb)
        end = max(end, b + 300)
        out.append((b / 1000.0, end / 1000.0, txt))
    # 防重叠
    for i in range(len(out) - 1):
        if out[i][1] > out[i + 1][0]:
            out[i] = (out[i][0], out[i + 1][0], out[i][2])
    return out


def _text(tokens, strip_punct):
    s = _join(tokens)
    if strip_punct:
        s = re.sub("[" + re.escape(ALL_PUNCT) + "]+", " ", s)
        s = re.sub(r"\s+", " ", s).strip()
        # 汉字之间不留空格
        s = re.sub(r"(?<=[一-鿿]) (?=[一-鿿])", " ", s)
    return s


def apply_replacements(cues):
    pairs = []
    try:
        with open(REPL_FILE, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    a, b = line.split("=", 1)
                    if a.strip():
                        pairs.append((a.strip(), b.strip()))
    except Exception:
        pass
    if not pairs:
        return cues
    res = []
    for b, e, t in cues:
        for a, c in pairs:
            t = t.replace(a, c)
        if t.strip():
            res.append((b, e, t))
    return res


def _ts(sec):
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return "%02d:%02d:%02d,%03d" % (h, m, s, ms)


def write_srt(cues, path):
    with open(path, "w", encoding="utf-8") as f:
        for i, (b, e, t) in enumerate(cues, 1):
            f.write("%d\n%s --> %s\n%s\n\n" % (i, _ts(b), _ts(e), t))


def cues_to_text(cues):
    """每条字幕一行：开始 --> 结束 | 文字。用户可改文字，也可改时间；删掉整行就是删这条字幕。"""
    return "\n".join("%s --> %s | %s" % (_ts(b), _ts(e), t.replace("\n", " ")) for b, e, t in cues)


_LINE = re.compile(r"^\s*(\d+):(\d+):(\d+)[,.](\d+)\s*(?:-->|→)\s*(\d+):(\d+):(\d+)[,.](\d+)\s*[|│]\s*(.*?)\s*$")


def text_to_cues(text):
    cues, bad = [], []
    for n, line in enumerate((text or "").splitlines(), 1):
        if not line.strip():
            continue
        m = _LINE.match(line)
        if not m:
            bad.append(n)
            continue
        g = m.groups()
        b = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3].ljust(3, "0")[:3]) / 1000.0
        e = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7].ljust(3, "0")[:3]) / 1000.0
        if g[8].strip():
            cues.append((b, max(e, b + 0.05), g[8].strip()))
    return cues, bad


# ───────────────────────── 在线更新 ─────────────────────────
VERSION = "1.2"
UPDATE_REPO = "MearX/qwen-subtitles-resolve"  # 打包脚本会填成 "用户名/仓库名"；留空表示开发版，不更新
SCRIPT_PATH = os.path.expanduser("~/Library/Application Support/Blackmagic Design/DaVinci Resolve/"
                                 "Fusion/Scripts/Utility/Qwen Subtitles.py")


def _vkey(v):
    return [int(x) if x.isdigit() else 0 for x in re.split(r"[.\-]", v.strip())]


def _get(url, timeout):
    code, body = http("GET", url, timeout=timeout)
    if code != 200:
        raise RuntimeError("下载失败 HTTP %s：%s" % (code, url.rsplit("/", 1)[-1]))
    return body


def check_update(rep, install=True):
    """从 GitHub 仓库取最新版本号；有新版就下载插件文件覆盖安装。返回提示文字。"""
    if not UPDATE_REPO:
        return "开发版，不检查更新"
    raw = "https://raw.githubusercontent.com/%s/main/" % UPDATE_REPO
    rep.log("检查更新…（当前 v%s）" % VERSION)
    latest = _get(raw + "%E7%89%88%E6%9C%AC.txt", 15).decode("utf-8").strip()
    if _vkey(latest) <= _vkey(VERSION):
        return "已是最新版 v%s" % VERSION
    if not install:
        return "有新版 v%s" % latest
    code = _get(raw + "%E5%8D%83%E9%97%AE%E5%AD%97%E5%B9%95%E8%AF%86%E5%88%AB.py", 60)
    worker = _get(raw + "asr_worker.py", 60)
    import ast
    ast.parse(code.decode("utf-8"))
    ast.parse(worker.decode("utf-8"))
    for path, data in ((SCRIPT_PATH, code), (LOCAL_WORKER, worker)):
        with open(path + ".new", "wb") as f:
            f.write(data)
        os.replace(path + ".new", path)
    rep.log("已更新到 v%s。关闭本窗口，重新从 工作区 → 脚本 打开即生效" % latest)
    return "已更新到 v%s，请关闭本窗口后重新打开插件" % latest


# ───────────────────────── 达芬奇 ─────────────────────────
def get_resolve():
    try:
        return resolve  # noqa: F821  菜单里运行时是全局变量
    except NameError:
        pass
    try:
        import DaVinciResolveScript as dvr
        return dvr.scriptapp("Resolve")
    except Exception:
        return None


def render_audio(resolve_app, project, timeline, rep):
    """把整条时间线的音频渲染成只有音频的 mp4（步骤 1），返回文件路径。"""
    for old_d in glob.glob(os.path.join(tempfile.gettempdir(), "qwen_*")):  # 清掉以前失败遗留的临时目录
        if time.time() - os.path.getmtime(old_d) > 3600:
            shutil.rmtree(old_d, ignore_errors=True)
    tmp = tempfile.mkdtemp(prefix="qwen_asr_")
    name = "audio_" + uuid.uuid4().hex[:8]
    rep.step(1, "running", "导出到 %s" % tmp)
    # 达芬奇 API 选不了 Wave 格式（界面里有，接口里设置会失败）；PCM 的 mov 太大（2 分钟 52MB）。
    # 实测 mp4 只导音频（AAC，约 320kbps）：同样 2 分钟只有约 5.5MB，识别效果没有差别。
    fmt, ext, acodec = "mp4", "mp4", "aac"
    codecs = project.GetRenderCodecs(fmt) or {}
    codec = codecs.get("H.264") or (list(codecs.values())[0] if codecs else "H264")

    old = project.GetCurrentRenderFormatAndCodec() or {}
    prev_page = resolve_app.GetCurrentPage()
    project.SetCurrentTimeline(timeline)
    # 必须先单独关掉视频，再设格式和其他参数，否则 StartRendering 会无故失败（实测）
    project.SetRenderSettings({"ExportVideo": False})
    if not project.SetCurrentRenderFormatAndCodec(fmt, codec):
        raise RuntimeError("设置渲染格式失败（mp4/%s）" % codec)
    ok = project.SetRenderSettings({
        "SelectAllFrames": True, "TargetDir": tmp, "CustomName": name,
        "ExportVideo": False, "ExportAudio": True, "AudioCodec": acodec,
    })
    if not ok:  # PCM 不行就退回 mp4 + AAC
        fmt, ext, acodec = "mp4", "mp4", "aac"
        codec = (project.GetRenderCodecs(fmt) or {}).get("H.264", "H264")
        project.SetCurrentRenderFormatAndCodec(fmt, codec)
        ok = project.SetRenderSettings({
            "SelectAllFrames": True, "TargetDir": tmp, "CustomName": name,
            "ExportVideo": False, "ExportAudio": True, "AudioCodec": acodec,
        })
    if not ok:
        raise RuntimeError("设置渲染参数失败")
    rep.log("音频导出格式：%s / %s" % (fmt, acodec))
    rep.log("渲染目录：%s" % tmp)
    job = None
    for _ in range(4):  # 达芬奇有时第一个任务会启动失败；删掉重建一次通常就好
        job = project.AddRenderJob()
        if not job:
            raise RuntimeError("创建渲染任务失败")
        started = False
        for _ in range(3):
            time.sleep(1)
            if project.StartRendering([job]):
                started = True
                break
        if started:
            break
        try:
            project.DeleteRenderJob(job)
        except Exception:
            pass
        job = None
    if not job:
        raise RuntimeError("启动渲染失败（请确认没有别的渲染正在进行）")
    rep.log("渲染任务已启动")
    time.sleep(1)
    while project.IsRenderingInProgress():
        st = project.GetRenderJobStatus(job) or {}
        pct = st.get("CompletionPercentage") or 0
        rep.progress(pct / 100.0, "导出音频 %d%%" % pct)
        time.sleep(0.5)
    status = project.GetRenderJobStatus(job) or {}
    if prev_page and prev_page != "deliver":  # 渲染时达芬奇会自己跳到交付页，渲染完切回去
        for _ in range(10):
            resolve_app.OpenPage(prev_page)
            time.sleep(0.5)
            if resolve_app.GetCurrentPage() == prev_page:
                break
    try:
        project.DeleteRenderJob(job)
    except Exception:
        pass
    # 还原渲染格式，并把视频导出打开
    try:
        project.SetRenderSettings({"ExportVideo": True, "ExportAudio": True})
        if old.get("format"):
            project.SetCurrentRenderFormatAndCodec(old["format"], old.get("codec", ""))
    except Exception:
        pass
    if status.get("CompletionPercentage") != 100:  # JobStatus 是本地化文字，不能直接比
        raise RuntimeError("音频渲染失败：%s" % status)
    files = glob.glob(os.path.join(tmp, name + "*." + ext)) or glob.glob(os.path.join(tmp, name + "*"))
    if not files:
        raise RuntimeError("没找到渲染出的音频文件（%s）" % tmp)
    rep.file("audio", files[0])
    rep.step(1, "done", "%.1f MB" % (os.path.getsize(files[0]) / 1048576.0))
    return files[0]


def import_to_pool(project, srt_path):
    """SRT 导入媒体池。
    实测：达芬奇 API 的 AppendToTimeline 会忽略起点，把字幕整体放到时间线末尾之后，
    位置是错的，所以不自动放；由用户把媒体池里的 SRT 拖到字幕轨（或 文件→导入→字幕…）。"""
    try:
        return bool(project.GetMediaPool().ImportMedia([srt_path]))
    except Exception:
        return False


def _pool_clips_for(folder, path):
    found = []
    for c in folder.GetClipList() or []:
        try:
            if os.path.abspath(c.GetClipProperty("File Path") or "") == os.path.abspath(path):
                found.append(c)
        except Exception:
            pass
    for sub in folder.GetSubFolderList() or []:
        found += _pool_clips_for(sub, path)
    return found


def apply_to_timeline(srt_path, timeline_id, overwrite, rep):
    """把 SRT 放到时间线字幕轨。实测：字幕轨为空时，AppendToTimeline 会从时间线起点开始放。"""
    app = get_resolve()
    project = app.GetProjectManager().GetCurrentProject()
    timeline = None
    for i in range(1, project.GetTimelineCount() + 1):
        t = project.GetTimelineByIndex(i)
        if t.GetUniqueId() == timeline_id:
            timeline = t
    if not timeline:
        raise RuntimeError("找不到识别时用的那条时间线（可能已被删除）")
    if project.GetCurrentTimeline().GetUniqueId() != timeline_id:
        project.SetCurrentTimeline(timeline)
    old = []
    if timeline.GetTrackCount("subtitle") >= 1:
        old = timeline.GetItemListInTrack("subtitle", 1) or []
    if old:
        if not overwrite:
            raise RuntimeError("字幕轨 1 里已有 %d 条字幕。勾选「覆盖字幕轨 1」再应用，或先手动清空。" % len(old))
        rep.log("清除字幕轨 1 里已有的 %d 条字幕" % len(old))
        timeline.DeleteClips(old)
    elif timeline.GetTrackCount("subtitle") < 1:
        timeline.AddTrack("subtitle")
    pool = project.GetMediaPool()
    # 达芬奇按文件路径认媒体池素材：路径相同就直接复用旧片段（里面还是旧字幕）。
    # 所以导入前先把媒体池里指向这个 SRT 的旧片段删掉（时间线上的旧字幕上面已经清了），
    # 再导入同一个文件，拿到的就是最新内容，也不会留下冗余文件和片段。
    stale = _pool_clips_for(pool.GetRootFolder(), srt_path)
    if stale:
        rep.log("删除媒体池里 %d 个旧的同名字幕片段" % len(stale))
        pool.DeleteClips(stale)
    items = pool.ImportMedia([srt_path])
    if not items:
        raise RuntimeError("SRT 导入媒体池失败")
    if not pool.AppendToTimeline([items[0]]):
        raise RuntimeError("放到时间线失败")
    n = len(timeline.GetItemListInTrack("subtitle", 1) or [])
    rep.log("已应用到时间线「%s」字幕轨 1：%d 条" % (timeline.GetName(), n))
    return n


def _print(*a):
    try:
        print(*a)
    except Exception:
        pass


# ───────────────────────── 进度界面 ─────────────────────────
STEPS = ["渲染音频（达芬奇导出）", "转换音频格式 / 上传", "语音识别", "切分字幕", "保存 SRT 并导入媒体池"]
ICON = {"pending": "○", "running": "▶", "done": "✓", "error": "✗"}


class Reporter(object):
    """把进度同时写到控制台和（若有）窗口控件。可从后台线程调用。"""

    def __init__(self, itm=None):
        self.itm = itm
        self.t0 = time.time()
        self.step_t0 = {}
        self.cancelled = False
        self.proc = None
        self.cur_step = 0
        self.running = False
        self.cues = []
        self.timeline_id = None
        self.lock = threading.RLock()

    def _set(self, wid, text):
        if not self.itm:
            return
        if wid != "elapsed" and self.running:
            try:
                self.itm["elapsed"].Text = "已用时 %s" % _tc(time.time() - self.t0)
            except Exception:
                pass
        try:
            with self.lock:
                self.itm[wid].Text = text
        except Exception:
            pass

    def _append(self, wid, line):
        if not self.itm:
            return
        try:
            with self.lock:
                try:
                    self.itm[wid].Append(line + "\n")
                except Exception:
                    self.itm[wid].PlainText = (self.itm[wid].PlainText or "") + line + "\n"
        except Exception:
            pass

    def log(self, msg):
        line = "[%s] %s" % (_tc(time.time() - self.t0), msg)
        _print("[千问字幕] " + line)
        try:  # 同时写文件，方便事后排查
            os.makedirs(OUT_DIR, exist_ok=True)
            with open(os.path.join(OUT_DIR, "运行日志.txt"), "a", encoding="utf-8") as f:
                f.write(time.strftime("%H:%M:%S ") + line + "\n")
        except Exception:
            pass
        self._append("log", line)
        self._set("status", msg)

    def step(self, i, state, detail=""):
        self.cur_step = i
        if state == "running":
            self.step_t0[i] = time.time()
        took = ""
        if state in ("done", "error") and i in self.step_t0:
            took = "  用时 %.1f 秒" % (time.time() - self.step_t0[i])
        self._set("s%d" % i, "%s  %d. %s    %s%s" % (ICON[state], i, STEPS[i - 1], detail, took))
        if state != "running" or detail:
            _print("[千问字幕] 步骤%d %s %s" % (i, state, detail))
            try:
                with open(os.path.join(OUT_DIR, "运行日志.txt"), "a", encoding="utf-8") as f:
                    f.write(time.strftime("%H:%M:%S ") + "  步骤%d %s %s\n" % (i, state, detail))
            except Exception:
                pass

    def progress(self, frac, text=""):
        frac = max(0.0, min(1.0, frac))
        n = int(frac * 30)
        self._set("bar", "%s%s  %3d%%  %s" % ("█" * n, "░" * (30 - n), int(frac * 100), text))

    def file(self, kind, path):
        self._set("f_" + kind, path)
        _print("[千问字幕] 文件(%s): %s" % (kind, path))

    def preview(self, line):
        _print("[千问字幕] 识别: " + line)
        if not self.itm:
            return
        try:  # 识别过程中每段文字实时加一行到表格里
            m = re.match(r"\[([\d:]+)\]\s*(.*)", line, re.S)
            tree = self.itm["tree"]
            it = tree.NewItem()
            it.Text[0] = "·"
            it.Text[1] = m.group(1) if m else ""
            it.Text[2] = ""
            it.Text[3] = (m.group(2) if m else line).replace("\n", " ")
            tree.AddTopLevelItem(it)
        except Exception:
            pass

    def reset(self):
        self.t0 = time.time()
        self.cancelled = False
        for i in range(1, 6):
            self._set("s%d" % i, "%s  %d. %s" % (ICON["pending"], i, STEPS[i - 1]))
        for k in ("audio", "wav", "json", "srt"):
            self._set("f_" + k, "")
        self._set("log", "")
        try:
            self.itm["tree"].Clear()
            self.itm["tree"].SetHeaderLabels(["段", "起始", "", "识别内容（实时）"])
        except Exception:
            pass
        self.progress(0.0, "")


# ───────────────────────── 主流程 ─────────────────────────
def run(opts, rep):
    cloud = opts.get("engine", "local") == "cloud"
    key = opts.get("key", "").strip()
    if cloud and not key:
        raise RuntimeError("云端引擎需要 API Key")
    app = get_resolve()
    if not app:
        raise RuntimeError("连不上达芬奇")
    pm = app.GetProjectManager()
    project = pm.GetCurrentProject()
    timeline = project.GetCurrentTimeline() if project else None
    if not timeline:
        raise RuntimeError("请先打开一条时间线")
    rep.log("项目「%s」时间线「%s」，引擎：%s" % (project.GetName(), timeline.GetName(),
                                              "云端千问" if cloud else opts.get("model", "")))
    tname = re.sub(r"[^\w\-一-鿿]+", "_", timeline.GetName())

    audio = render_audio(app, project, timeline, rep)
    try:
        if cloud:
            rep.step(2, "running", "上传到千问临时存储")
            url = upload_temp(opts["base"], key, audio, rep.log)
            rep.step(2, "done")
            rep.step(3, "running", "云端识别中…")
            result = transcribe(opts["base"], key, url, opts["language"], rep.log)
            rep.step(3, "done")
            raw = result
        else:
            raw, result = local_transcribe(audio, opts.get("model", LOCAL_MODELS[0][1]),
                                           opts.get("context", ""), opts["language"], rep)
    finally:
        shutil.rmtree(os.path.dirname(audio), ignore_errors=True)  # 渲染出的音频用完即删

    rep.timeline_id = timeline.GetUniqueId()
    rep.step(4, "running")
    os.makedirs(OUT_DIR, exist_ok=True)
    stamp = time.strftime("%m%d_%H%M%S")
    jpath = os.path.join(OUT_DIR, "%s_%s.json" % (tname, stamp))
    with open(jpath, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False)
    rep.file("json", jpath)
    cues = apply_replacements(build_cues(result, opts["max_chars"], opts["strip"]))
    if not cues:
        raise RuntimeError("没有识别到语音")
    rep.step(4, "done", "%d 条字幕" % len(cues))

    rep.step(5, "running")
    srt = os.path.join(OUT_DIR, "%s_%s.srt" % (tname, stamp))
    write_srt(cues, srt)
    rep.file("srt", srt)
    rep.log("SRT 已保存：%s" % srt)
    pooled = opts["place"] and import_to_pool(project, srt)
    rep.step(5, "done", "已导入媒体池" if pooled else "未导入媒体池")
    if opts.get("reveal", True):
        try:
            subprocess.Popen(["open", "-R", srt])
        except Exception:
            pass
    # 最终字幕清单替换掉“实时识别”区，方便逐条核对
    rep.cues = cues
    rep.progress(1.0, "完成")
    rep.log("完成：%d 条字幕。可直接在右侧校对修改，改完点「应用到时间线」。" % len(cues))
    return srt


def get_ui():
    """返回 (fusion, bmd)；在达芬奇内部是全局变量，外部运行则通过脚本接口取。"""
    try:
        return fusion, bmd  # noqa: F821
    except NameError:
        pass
    try:
        import DaVinciResolveScript as dvr
        import BlackmagicFusion as bmd_
        fu = dvr.scriptapp("Resolve").Fusion()
        return (fu, bmd_) if fu else (None, None)
    except Exception:
        return None, None


def show_ui():
    conf = load_conf()
    key0 = os.environ.get("DASHSCOPE_API_KEY") or conf.get("api_key", "")
    fu, bmd_ = get_ui()
    if not fu:
        return False
    ui = fu.UIManager
    disp = bmd_.UIDispatcher(ui)

    def row(label, *widgets):
        return ui.HGroup({"Weight": 0}, [ui.Label({"Text": label, "Weight": 0.14})] + list(widgets))

    def ro(wid):
        return ui.LineEdit({"ID": wid, "ReadOnly": True, "Weight": 0.86})

    win = disp.AddWindow(
        {"ID": "QwenAsr", "WindowTitle": "千问字幕识别", "Geometry": [200, 60, 1000, 860],
         "WindowFlags": {"Window": True, "WindowStaysOnTopHint": True}},
        ui.VGroup([
            row("识别引擎", ui.ComboBox({"ID": "engine", "Weight": 0.5}),
                ui.Label({"Text": "语言", "Weight": 0.08}), ui.ComboBox({"ID": "lang", "Weight": 0.28})),
            row("专有名词", ui.LineEdit({"ID": "context", "Text": conf.get("context", ""),
                                         "PlaceholderText": "空格分隔，让识别偏向这些词，如：影石 Ace Pro 大疆 Osmo",
                                         "Weight": 0.86})),
            row("每行字数", ui.SpinBox({"ID": "maxc", "Minimum": 6, "Maximum": 40,
                                         "Value": int(conf.get("max_chars", 16)), "Weight": 0.12}),
                ui.CheckBox({"ID": "strip", "Text": "去掉标点", "Checked": bool(conf.get("strip_punct", True)),
                             "Weight": 0.2}),
                ui.CheckBox({"ID": "place", "Text": "SRT 导入媒体池", "Checked": True, "Weight": 0.25}),
                ui.CheckBox({"ID": "reveal", "Text": "在访达中选中 SRT", "Checked": True, "Weight": 0.29})),
            row("云端 Key", ui.LineEdit({"ID": "key", "Text": key0, "EchoMode": "Password",
                                          "PlaceholderText": "仅云端引擎需要", "Weight": 0.5}),
                ui.Label({"Text": "地域", "Weight": 0.08}), ui.ComboBox({"ID": "region", "Weight": 0.28})),
            ui.HGroup({"Weight": 0}, [
                ui.Button({"ID": "go", "Text": "开始识别", "Weight": 0.3}),
                ui.Button({"ID": "stop", "Text": "停止", "Weight": 0.15}),
                ui.Label({"ID": "elapsed", "Text": "", "Weight": 0.55})]),
            ui.Label({"Text": "—— 进度 ——", "Weight": 0, "Alignment": {"AlignHCenter": True}}),
            ui.Label({"ID": "s1", "Weight": 0}), ui.Label({"ID": "s2", "Weight": 0}),
            ui.Label({"ID": "s3", "Weight": 0}), ui.Label({"ID": "s4", "Weight": 0}),
            ui.Label({"ID": "s5", "Weight": 0}),
            ui.Label({"ID": "bar", "Weight": 0}),
            row("音频文件", ro("f_audio")), row("转换后 WAV", ro("f_wav")),
            row("识别原始结果", ro("f_json")), row("SRT 字幕", ro("f_srt")),
            ui.HGroup({"Weight": 1}, [
                ui.VGroup({"Weight": 0.35}, [ui.Label({"Text": "运行日志", "Weight": 0}),
                                             ui.TextEdit({"ID": "log", "ReadOnly": True, "Weight": 1})]),
                ui.VGroup({"Weight": 0.65}, [
                    ui.Label({"ID": "editlabel", "Text": "识别内容（实时）", "Weight": 0}),
                    ui.Tree({"ID": "tree", "ColumnCount": 4, "Weight": 1,
                             "Events": {"ItemChanged": True, "ItemDoubleClicked": True, "ItemClicked": True,
                                        "CurrentItemChanged": True, "ItemActivated": True},
                             "RootIsDecorated": False, "AlternatingRowColors": True,
                             "SelectionMode": "ExtendedSelection"}),
                    ui.HGroup({"ID": "frbar", "Weight": 0}, [
                        ui.Label({"Text": "查找", "Weight": 0.07}),
                        ui.LineEdit({"ID": "find", "Weight": 0.25, "PlaceholderText": "如：啊"}),
                        ui.Label({"Text": "替换为", "Weight": 0.1}),
                        ui.LineEdit({"ID": "repl", "Weight": 0.25, "PlaceholderText": "留空=删除"}),
                        ui.Button({"ID": "r_all", "Text": "全部替换", "Weight": 0.15, "Enabled": False}),
                        ui.Button({"ID": "r_next", "Text": "查找下一个", "Weight": 0.18, "Enabled": False})]),
                    ui.HGroup({"ID": "frbar2", "Weight": 0}, [
                        ui.CheckBox({"ID": "remember", "Text": "记住这条替换（以后识别自动应用）", "Weight": 0.5}),
                        ui.Button({"ID": "r_del", "Text": "删除选中行", "Weight": 0.2, "Enabled": False}),
                        ui.Button({"ID": "r_undo", "Text": "撤销", "Weight": 0.15, "Enabled": False})]),
                ]),
            ]),
            ui.HGroup({"Weight": 0}, [
                ui.CheckBox({"ID": "autosave", "Text": "修改后自动保存 SRT", "Checked": True, "Weight": 0.3}),
                ui.CheckBox({"ID": "overwrite", "Text": "覆盖字幕轨 1 已有字幕", "Checked": False, "Weight": 0.3}),
                ui.Label({"ID": "savestat", "Text": "", "Weight": 0.4})]),
            ui.HGroup({"Weight": 0}, [
                ui.Button({"ID": "save", "Text": "保存 SRT", "Enabled": False}),
                ui.Button({"ID": "apply", "Text": "应用到时间线", "Enabled": False}),
                ui.Button({"ID": "reveal_btn", "Text": "在访达中显示 SRT"}),
                ui.Button({"ID": "upd", "Text": "检查更新 v%s" % VERSION}),
                ui.Button({"ID": "close", "Text": "关闭"})]),
        ]))
    itm = win.GetItems()
    for label, _m in LOCAL_MODELS:
        itm["engine"].AddItem(label)
    itm["engine"].AddItem("云端 千问 API（需 Key，音频上传阿里云）")
    itm["engine"].CurrentIndex = int(conf.get("engine_idx", 0))
    for label, code in LANGS:
        itm["lang"].AddItem(label)
    itm["lang"].CurrentIndex = next((i for i, l in enumerate(LANGS) if l[1] == conf.get("language", "zh")), 0)
    for label, url in REGIONS:
        itm["region"].AddItem(label)
    itm["region"].CurrentIndex = next((i for i, r in enumerate(REGIONS)
                                       if r[1] == conf.get("base_url", REGIONS[0][1])), 0)

    rep = Reporter(itm)
    rep.reset()
    rep._set("status", "")
    state = {"running": False, "srt": "", "editable": False, "cues": [], "undo": [], "refreshing": False}

    def ticker():
        while state["running"]:
            rep._set("elapsed", "已用时 %s" % _tc(time.time() - rep.t0))
            time.sleep(1)

    def work(opts):
        try:
            state["srt"] = run(opts, rep)
            state["cues"] = [list(c) for c in rep.cues]
            state["undo"] = []
            show_editor()
            for w in ("save", "apply", "r_all", "r_next", "r_del"):
                itm[w].Enabled = True
            state["editable"] = True
            itm["savestat"].Text = "已识别 %d 条。双击「字幕」列的文字即可修改（时间码不能改）" % len(state["cues"])
        except Exception as ex:
            if rep.cur_step:
                rep.step(rep.cur_step, "error", str(ex)[:200])
            rep.log("出错：%s" % ex)
            rep._append("log", traceback.format_exc()[-800:])
        finally:
            state["running"] = False
            rep.running = False
            rep._set("elapsed", "已用时 %s（结束）" % _tc(time.time() - rep.t0))
            try:
                itm["go"].Enabled = True
            except Exception:
                pass

    def on_go(ev):
        if state["running"]:
            return
        ei = itm["engine"].CurrentIndex
        cloud = ei >= len(LOCAL_MODELS)
        opts = {"engine": "cloud" if cloud else "local",
                "model": LOCAL_MODELS[min(ei, len(LOCAL_MODELS) - 1)][1],
                "context": itm["context"].Text, "key": itm["key"].Text,
                "base": REGIONS[itm["region"].CurrentIndex][1],
                "language": LANGS[itm["lang"].CurrentIndex][1], "max_chars": itm["maxc"].Value,
                "strip": itm["strip"].Checked, "place": itm["place"].Checked,
                "reveal": itm["reveal"].Checked}
        if cloud and not opts["key"].strip():
            rep.log("云端引擎需要先填写 API Key")
            return
        c2 = load_conf()
        c2.update({"engine_idx": ei, "context": opts["context"], "api_key": opts["key"].strip(),
                   "base_url": opts["base"], "language": opts["language"],
                   "max_chars": opts["max_chars"], "strip_punct": opts["strip"]})
        save_conf(c2)
        rep.reset()
        state["editable"] = False
        itm["editlabel"].Text = "识别内容（实时）"
        for w in ("save", "apply", "r_all", "r_next", "r_del", "r_undo"):
            itm[w].Enabled = False
        itm["go"].Enabled = False
        state["running"] = True
        rep.running = True
        work(opts)  # 达芬奇的窗口循环不会让后台线程运行，所以直接在处理函数里同步跑

    def on_stop(ev):
        if state["running"]:
            rep.cancelled = True
            rep.log("正在停止…")
            if rep.proc:
                try:
                    rep.proc.terminate()
                except Exception:
                    pass

    # ── 校对表格：数据放在 state["cues"]，表格只显示；只有「字幕」列可改 ──
    TEXT_COL = 3

    def show_editor():
        itm["editlabel"].Text = "字幕校对（双击「字幕」列修改文字；时间码只读）"
        tree = itm["tree"]
        try:
            tree.SetHeaderLabels(["序号", "开始", "结束", "字幕"])
            for i, w in enumerate((50, 110, 110, 420)):
                tree.ColumnWidth[i] = w
        except Exception:
            pass
        refresh_tree()

    def refresh_tree(select=None):
        tree = itm["tree"]
        state["refreshing"] = True
        try:
            tree.Clear()
            for i, (b, e, t) in enumerate(state["cues"]):
                it = tree.NewItem()
                it.Text[0] = str(i + 1)
                it.Text[1] = _ts(b)
                it.Text[2] = _ts(e)
                it.Text[3] = t
                try:
                    it.Flags = {"ItemIsSelectable": True, "ItemIsEnabled": True, "ItemIsEditable": True}
                except Exception:
                    pass
                tree.AddTopLevelItem(it)
                if select is not None and i == select:
                    try:
                        tree.SetCurrentItem(it)
                    except Exception:
                        pass
        finally:
            state["refreshing"] = False

    def push_undo():
        state["undo"].append([list(c) for c in state["cues"]])
        del state["undo"][:-30]
        itm["r_undo"].Enabled = True

    def do_save(quiet=False):
        if not state["srt"]:
            return None
        cues = [(b, e, t.strip()) for b, e, t in state["cues"] if t.strip()]
        if not cues:
            itm["savestat"].Text = "⚠ 没有可保存的字幕"
            return None
        write_srt(cues, state["srt"])
        rep.cues = cues
        itm["savestat"].Text = "已保存 %d 条  %s" % (len(cues), time.strftime("%H:%M:%S"))
        if not quiet:
            rep.log("SRT 已保存：%s（%d 条）" % (state["srt"], len(cues)))
        return cues

    def autosave():
        if state["editable"] and itm["autosave"].Checked:
            do_save(quiet=True)

    def on_item_changed(ev):
        if state["refreshing"] or not state["editable"]:
            return
        try:
            it, col = ev["item"], ev["column"]
            idx = int(it.Text[0]) - 1
            cue = state["cues"][idx]
        except Exception:
            return
        if col == TEXT_COL:
            new = it.Text[3]
            if new != cue[2]:
                push_undo()
                cue[2] = new
                autosave()
        else:  # 时间码、序号不允许改：立刻还原
            state["refreshing"] = True
            try:
                it.Text[1] = _ts(cue[0])
                it.Text[2] = _ts(cue[1])
                it.Text[0] = str(idx + 1)
            finally:
                state["refreshing"] = False
            itm["savestat"].Text = "时间码不能修改（只能改「字幕」列）"

    def on_dbl(ev):
        try:
            itm["tree"].EditItem(ev["item"], TEXT_COL)
        except Exception:
            pass

    def count_matches(q):
        return sum(c[2].count(q) for c in state["cues"]) if q else 0

    def on_find_changed(ev):
        q = itm["find"].Text
        if q and state["editable"]:
            n = sum(1 for c in state["cues"] if q in c[2])
            itm["savestat"].Text = "找到 %d 处（%d 条字幕）" % (count_matches(q), n)

    def on_replace_all(ev):
        q, r = itm["find"].Text, itm["repl"].Text
        if not state["editable"] or not q:
            itm["savestat"].Text = "请先在「查找」里填要找的词"
            return
        total = count_matches(q)
        if not total:
            itm["savestat"].Text = "没有找到「%s」" % q
            return
        push_undo()
        out = []
        for b, e, t in state["cues"]:
            t2 = t.replace(q, r)
            if t2.strip():
                out.append([b, e, t2])
        dropped = len(state["cues"]) - len(out)
        state["cues"] = out
        refresh_tree()
        if itm["remember"].Checked:
            _remember(q, r)
        autosave()
        itm["savestat"].Text = "已替换 %d 处%s%s" % (
            total, "，删空了 %d 条字幕" % dropped if dropped else "", "；已记入替换表" if itm["remember"].Checked else "")

    def _remember(q, r):
        os.makedirs(CONF_DIR, exist_ok=True)
        line = "%s=%s" % (q, r)
        try:
            with open(REPL_FILE, "r", encoding="utf-8") as f:
                if line in [x.strip() for x in f]:
                    return
        except Exception:
            pass
        with open(REPL_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def on_find_next(ev):
        q = itm["find"].Text
        if not q or not state["editable"]:
            return
        cues = state["cues"]
        start = state.get("find_pos", -1) + 1
        for k in range(len(cues)):
            i = (start + k) % len(cues)
            if q in cues[i][2]:
                state["find_pos"] = i
                refresh_tree(select=i)
                itm["savestat"].Text = "第 %d 条：%s" % (i + 1, cues[i][2])
                return
        itm["savestat"].Text = "没有找到「%s」" % q

    def selected_indexes():
        idxs = []
        try:
            its = itm["tree"].SelectedItems()
            its = list(its.values()) if isinstance(its, dict) else list(its)
            for it in its:
                idxs.append(int(it.Text[0]) - 1)
        except Exception:
            try:
                idxs.append(int(itm["tree"].CurrentItem().Text[0]) - 1)
            except Exception:
                pass
        return sorted(set(idxs))

    def on_delete_rows(ev):
        idxs = selected_indexes()
        if not idxs:
            itm["savestat"].Text = "请先在表格里选中要删除的字幕行"
            return
        push_undo()
        state["cues"] = [c for i, c in enumerate(state["cues"]) if i not in idxs]
        refresh_tree()
        autosave()
        itm["savestat"].Text = "已删除 %d 条" % len(idxs)

    def on_undo(ev):
        if state["undo"]:
            state["cues"] = state["undo"].pop()
            refresh_tree()
            autosave()
            itm["savestat"].Text = "已撤销"
        itm["r_undo"].Enabled = bool(state["undo"])

    def on_save(ev):
        do_save()

    def on_apply(ev):
        if not state["editable"] or state["running"]:
            return
        if not do_save(quiet=True):
            return
        itm["apply"].Enabled = False
        try:
            n = apply_to_timeline(state["srt"], rep.timeline_id, itm["overwrite"].Checked, rep)
            itm["savestat"].Text = "✓ 已应用到时间线：%d 条" % n
        except Exception as ex:
            rep.log("应用失败：%s" % ex)
            itm["savestat"].Text = "✗ " + str(ex)[:60]
        itm["apply"].Enabled = True

    def on_reveal(ev):
        if state["srt"] and os.path.exists(state["srt"]):
            subprocess.Popen(["open", "-R", state["srt"]])
        else:
            subprocess.Popen(["open", OUT_DIR])

    win.On["go"].Clicked = on_go
    win.On["stop"].Clicked = on_stop
    win.On["reveal_btn"].Clicked = on_reveal
    def on_update(ev):
        try:
            itm["savestat"].Text = check_update(rep)
        except Exception as ex:
            itm["savestat"].Text = "检查更新失败：%s" % str(ex)[:50]
            rep.log("检查更新失败：%s" % ex)

    win.On["upd"].Clicked = on_update
    win.On["save"].Clicked = on_save
    win.On["apply"].Clicked = on_apply
    win.On["tree"].ItemChanged = on_item_changed
    win.On["tree"].ItemDoubleClicked = on_dbl
    win.On["find"].TextChanged = on_find_changed
    win.On["r_all"].Clicked = on_replace_all
    win.On["r_next"].Clicked = on_find_next
    win.On["r_del"].Clicked = on_delete_rows
    win.On["r_undo"].Clicked = on_undo
    win.On["close"].Clicked = lambda ev: disp.ExitLoop()
    win.On["QwenAsr"].Close = lambda ev: disp.ExitLoop()
    win.Show()
    disp.RunLoop()
    win.Hide()
    return True


def main():
    if show_ui():
        return
    # 没有界面（外部运行且拿不到 UI）：只有显式加 --run 才直接识别当前时间线
    if "--run" not in sys.argv:
        _print("没有可用的界面。请在达芬奇里从 工作区 → 脚本 启动；或加 --run 直接识别当前时间线。")
        return
    conf = load_conf()
    opts = {"engine": "local", "model": LOCAL_MODELS[0][1], "context": conf.get("context", ""),
            "language": conf.get("language", "zh"), "max_chars": conf.get("max_chars", 16),
            "strip": conf.get("strip_punct", True), "place": True, "reveal": True}
    try:
        _print(run(opts, Reporter(None)))
    except Exception as ex:
        _print("出错：%s" % ex)


if __name__ == "__main__":
    main()
