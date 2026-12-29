#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""emrcp-web: emrcp 的网页版种子提交入口，与 links.txt 流程共用配置和 IMDb 同源规则。"""
import os
import re
import sys
import json
import time
import uuid
import socket
import html
import threading
import urllib.parse
import hmac
import hashlib
import secrets
from datetime import datetime, timedelta

import requests
from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from werkzeug.security import check_password_hash, generate_password_hash

EMRCP_HOME = os.environ.get("EMRCP_HOME", "/home/boxbox")
QB_CONFIG_PATH = os.path.join(EMRCP_HOME, "box_qb_config.json")
SITE_CONFIG_PATH = os.path.join(EMRCP_HOME, "site_config.json")
WEB_PREFS_PATH = os.path.join(EMRCP_HOME, "emrcp_web.json")
SEEN_PATH = os.path.join(EMRCP_HOME, "emrcp_web_seen.json")
FAILED_PATH = os.path.join(EMRCP_HOME, "emrcp_web_failed.txt")
AUTH_PATH = os.path.join(EMRCP_HOME, "emrcp_web_auth.json")
SECRET_PATH = os.path.join(EMRCP_HOME, "emrcp_web_secret.key")
RUN_LOG_PATH = os.path.join(EMRCP_HOME, "logs_bdmv", "emrcp_web.log")
LINKS_PATH = os.path.join(EMRCP_HOME, "links.txt")

WEB_TOKEN = os.environ.get("EMRCP_WEB_TOKEN", "").strip()
HOST = os.environ.get("EMRCP_WEB_HOST", "127.0.0.1").strip() or "127.0.0.1"
PORT = int(os.environ.get("EMRCP_WEB_PORT", "5001"))

FIXED_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/80.0.3987.132 Safari/537.36")

DEFAULT_QB_CONFIG = {
    "address": "http://127.0.0.1:8080",
    "username": "admin",
    "password": "",
    "tmdb_api_key": "",
    "download_base_path": "/home/boxbox/qbittorrent/download",
    "metadata_save_path": "/home/boxbox/title",
    "bdmv_mode": "skip",
    "archive_dir": "",
}
DEFAULT_PREFS = {"interval_sec": 5}

_UI_NOISE = re.compile(r"(?:种子详情|类型\s*[:：]|全选|全不选|-->|Powered by)", re.I)
_RELEASE_NOISE = re.compile(
    r"(?:\b(?:s\d{1,2}e\d{1,2}|s\d{1,2}|e\d{1,2}|1080p|2160p|720p|4k|hdr|dv|"
    r"web-?dl|bluray|blu-?ray|remux|x264|x265|h264|h265|hevc|atmos|dts|aac|"
    r"bdmv|iso)\b|[.\[\]_])", re.I)
_CJK = re.compile(r"[\u3400-\u9fff]")

app = Flask(__name__, root_path=os.path.dirname(os.path.abspath(__file__)))
state_lock = threading.RLock()
qb_session = requests.Session()
detail_session = requests.Session()
dl_session = requests.Session()
logs = []
results = []
submitting = False
seen = set()
qb_config = {}
site_config = {}
prefs = dict(DEFAULT_PREFS)


# ---------------- 配置读写 ----------------
def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return json.loads(json.dumps(default))


def save_json(path, data, private=False):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600 if private else 0o644)
    os.replace(tmp, path)


SHARED_CALLBACK_DIRS = (
    "title", "logs_bdmv", "Emby", "MyEmby",
    "MyEmby/WEB-DL", "MyEmby/Remux", "MyEmby/Encode", ".torcp",
)


def _chown_to_home(path, st, mode=None):
    cur = os.stat(path)
    if cur.st_uid != st.st_uid or cur.st_gid != st.st_gid:
        os.chown(path, st.st_uid, st.st_gid)
    if mode is not None and not (cur.st_mode & 0o200):
        os.chmod(path, mode)


def _shared_callback_paths():
    paths = [os.path.join(EMRCP_HOME, rel) for rel in SHARED_CALLBACK_DIRS]
    for key in ("download_base_path", "metadata_save_path", "archive_dir"):
        val = (qb_config.get(key) or "").strip()
        if val:
            paths.append(val)
    paths.append(os.path.dirname(RUN_LOG_PATH))
    home = os.path.abspath(EMRCP_HOME)
    out = []
    for p in paths:
        if not p:
            continue
        ap = os.path.abspath(p)
        if ap != home and not ap.startswith(home + os.sep):
            continue
        if ap not in out:
            out.append(ap)
    return out


def ensure_shared_dirs():
    if not hasattr(os, "geteuid") or os.geteuid() != 0 or not os.path.isdir(EMRCP_HOME):
        return
    st = os.stat(EMRCP_HOME)
    for path in _shared_callback_paths():
        if not os.path.isdir(path):
            continue
        try:
            _chown_to_home(path, st, 0o755)
        except Exception:
            pass


def load_all_config():
    global qb_config, site_config, prefs
    qb_config = load_json(QB_CONFIG_PATH, DEFAULT_QB_CONFIG)
    for k, v in DEFAULT_QB_CONFIG.items():
        qb_config.setdefault(k, v)
    if qb_config.get("bdmv_mode") not in ("skip", "pack"):
        qb_config["bdmv_mode"] = "skip"
    site_config = load_json(SITE_CONFIG_PATH, {"site_keywords": {}})
    if not isinstance(site_config.get("site_keywords"), dict):
        site_config["site_keywords"] = {}
    for entry in site_config["site_keywords"].values():
        if isinstance(entry, dict) and not entry.get("_id"):
            sig = "|".join(str(entry.get(k) or "") for k in ("name", "hostname", "cookie", "passkey"))
            entry["_id"] = hashlib.md5(sig.encode("utf-8")).hexdigest()[:8]
    prefs = load_json(WEB_PREFS_PATH, DEFAULT_PREFS)
    prefs.setdefault("interval_sec", 5)
    try:
        prefs["interval_sec"] = max(0, int(prefs.get("interval_sec") or 0))
    except (TypeError, ValueError):
        prefs["interval_sec"] = 5
    save_json(QB_CONFIG_PATH, qb_config)
    save_json(SITE_CONFIG_PATH, site_config)
    save_json(WEB_PREFS_PATH, prefs, private=True)
    ensure_shared_dirs()


def save_qb_config():
    save_json(QB_CONFIG_PATH, qb_config)


def save_site_config():
    save_json(SITE_CONFIG_PATH, site_config)


def save_prefs():
    save_json(WEB_PREFS_PATH, prefs, private=True)


def load_seen():
    global seen
    d = load_json(SEEN_PATH, [])
    seen = set(str(x) for x in d) if isinstance(d, list) else set()


def persist_seen():
    save_json(SEEN_PATH, sorted(seen), private=True)


def load_failed_urls():
    try:
        with open(FAILED_PATH, "r", encoding="utf-8", errors="replace") as f:
            out, got = [], set()
            for line in f:
                u = line.strip()
                if u and u not in got:
                    got.add(u)
                    out.append(u)
            return out
    except OSError:
        return []


def append_failed_url(url):
    u = (url or "").strip()
    if not u:
        return False
    with state_lock:
        if u in set(load_failed_urls()):
            return False
        try:
            with open(FAILED_PATH, "a", encoding="utf-8") as f:
                f.write(u + "\n")
            os.chmod(FAILED_PATH, 0o600)
            return True
        except OSError as e:
            add_log("ERROR", "失败归档写入异常: %s" % e)
            return False


def clear_failed_urls():
    with state_lock:
        try:
            if os.path.exists(FAILED_PATH):
                os.remove(FAILED_PATH)
        except OSError as e:
            add_log("ERROR", "失败归档清空异常: %s" % e)


load_all_config()
load_seen()


def add_log(level, msg):
    entry = {"time": datetime.now().strftime("%H:%M:%S"), "level": level, "msg": msg}
    with state_lock:
        logs.append(entry)
        logs[:] = logs[-400:]
    line = "[%s] [%s] %s" % (entry["time"], level, msg)
    try:
        parent = os.path.dirname(RUN_LOG_PATH)
        if parent:
            os.makedirs(parent, exist_ok=True)
            ensure_shared_dirs()
        with open(RUN_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def add_result(r):
    with state_lock:
        results.append(r)


auth = None
OPEN_PATHS = ("/login", "/setup", "/api/login", "/api/setup", "/favicon.ico")


def load_auth():
    global auth
    secret = load_json(SECRET_PATH, {}).get("secret")
    if not isinstance(secret, str) or len(secret) < 32:
        secret = secrets.token_hex(32)
        save_json(SECRET_PATH, {"secret": secret}, private=True)
    app.secret_key = secret
    app.permanent_session_lifetime = timedelta(days=7)
    d = load_json(AUTH_PATH, None)
    if isinstance(d, dict) and d.get("username") and d.get("password_hash"):
        auth = {"username": str(d["username"]), "password_hash": str(d["password_hash"])}
    else:
        auth = None


def save_auth():
    save_json(AUTH_PATH, auth, private=True)


load_auth()


def check_token():
    if not WEB_TOKEN:
        return True
    if session.get("token_ok"):
        return True
    return hmac.compare_digest(request.headers.get("X-Token", ""), WEB_TOKEN)


@app.before_request
def auth_guard():
    p = request.path
    if p.startswith("/static/") or p in OPEN_PATHS:
        return None
    if not check_token():
        if p.startswith("/api/"):
            return jsonify({"ok": False, "need_token": True, "msg": "访问口令错误"}), 401
        return redirect(url_for("page_setup" if auth is None else "page_login"))
    if auth is None:
        if p.startswith("/api/"):
            return jsonify({"ok": False, "need_setup": True, "msg": "请先设置管理员账号"}), 401
        return redirect(url_for("page_setup"))
    if not hmac.compare_digest(str(session.get("user") or ""), auth["username"]):
        if p.startswith("/api/"):
            return jsonify({"ok": False, "need_login": True, "msg": "请先登录"}), 401
        return redirect(url_for("page_login"))
    return None


@app.route("/setup", methods=["GET"])
def page_setup():
    if auth is not None:
        return redirect(url_for("page_login"))
    return render_template("auth.html", mode="setup", token_required=bool(WEB_TOKEN))


@app.route("/login", methods=["GET"])
def page_login():
    if auth is None:
        return redirect(url_for("page_setup"))
    if hmac.compare_digest(str(session.get("user") or ""), auth["username"]):
        return redirect(url_for("index"))
    return render_template("auth.html", mode="login", token_required=bool(WEB_TOKEN))


@app.route("/logout")
def page_logout():
    session.clear()
    return redirect(url_for("page_login"))


@app.route("/api/setup", methods=["POST"])
def api_setup():
    global auth
    if auth is not None:
        return jsonify({"ok": False, "msg": "管理员账号已存在"}), 403
    d = request.get_json(force=True) or {}
    if WEB_TOKEN and not check_token():
        return jsonify({"ok": False, "msg": "访问口令错误"}), 401
    u = str(d.get("username") or "").strip()
    pw = str(d.get("password") or "")
    if len(u) < 2 or len(u) > 40:
        return jsonify({"ok": False, "msg": "用户名需 2~40 个字符"})
    if len(pw) < 8:
        return jsonify({"ok": False, "msg": "密码至少 8 位"})
    if pw != str(d.get("confirm") or ""):
        return jsonify({"ok": False, "msg": "两次密码不一致"})
    auth = {"username": u, "password_hash": generate_password_hash(pw, method="pbkdf2:sha256:150000")}
    save_auth()
    session.permanent = True
    session["user"] = u
    session["token_ok"] = True
    add_log("INFO", "已创建管理员账号: %s" % u)
    return jsonify({"ok": True})


@app.route("/api/login", methods=["POST"])
def api_login():
    if auth is None:
        return jsonify({"ok": False, "need_setup": True, "msg": "请先设置管理员账号"}), 401
    d = request.get_json(force=True) or {}
    if WEB_TOKEN and not check_token():
        return jsonify({"ok": False, "msg": "访问口令错误"}), 401
    u = str(d.get("username") or "").strip()
    pw = str(d.get("password") or "")
    if not (hmac.compare_digest(u, auth["username"]) and check_password_hash(auth["password_hash"], pw)):
        add_log("WARN", "登录失败: %s" % u)
        return jsonify({"ok": False, "msg": "用户名或密码错误"}), 401
    session.permanent = True
    session["user"] = auth["username"]
    session["token_ok"] = True
    add_log("INFO", "登录成功: %s" % u)
    return jsonify({"ok": True})


@app.route("/api/auth/password", methods=["POST"])
def api_change_password():
    d = request.get_json(force=True) or {}
    old = str(d.get("old_password") or "")
    new = str(d.get("new_password") or "")
    if not check_password_hash(auth["password_hash"], old):
        return jsonify({"ok": False, "msg": "原密码错误"})
    if len(new) < 8:
        return jsonify({"ok": False, "msg": "新密码至少 8 位"})
    auth["password_hash"] = generate_password_hash(new, method="pbkdf2:sha256:150000")
    save_auth()
    add_log("INFO", "登录密码已修改")
    return jsonify({"ok": True})


# ---------------- 站点配置视图 ----------------
def sites_as_list():
    out = []
    seen_ids = set()
    for keyword, s in site_config["site_keywords"].items():
        if not isinstance(s, dict):
            continue
        sid = s.get("_id")
        if sid and sid in seen_ids:
            continue
        if sid:
            seen_ids.add(sid)
        item = dict(s)
        item["_id"] = sid or uuid.uuid4().hex[:8]
        item["keywords"] = ", ".join(
            k for k, v in site_config["site_keywords"].items()
            if isinstance(v, dict) and (v.get("_id") == item["_id"] or (not sid and v is s))
        )
        out.append(item)
    return out


def normalize_site(d):
    s = {
        "_id": str(d.get("_id") or uuid.uuid4().hex[:8]),
        "name": str(d.get("name") or "").strip(),
        "hostname": str(d.get("hostname") or "").strip(),
        "cookie": normalize_cookie_input(d.get("cookie")),
        "passkey": str(d.get("passkey") or "").strip(),
        "savepath": str(d.get("savepath") or "").strip(),
        "dir_pattern": str(d.get("dir_pattern") or "").strip(),
        "filter_include": str(d.get("filter_include") or "").strip(),
        "filter_include_mode": str(d.get("filter_include_mode") or "or"),
        "filter_exclude": str(d.get("filter_exclude") or "").strip(),
        "filter_exclude_mode": str(d.get("filter_exclude_mode") or "or"),
        "filter_size_min": str(d.get("filter_size_min") or "").strip(),
        "filter_size_max": str(d.get("filter_size_max") or "").strip(),
        "filter_resolution": str(d.get("filter_resolution") or "").strip(),
    }
    return s


def normalize_cookie_input(text):
    s = str(text or "").strip()
    if not s:
        return ""
    if s.lower().startswith("curl ") or re.search(r"(?im)^\s*(cookie|user-agent)\s*:", s):
        cookie, _ua = parse_browser_config(s)
        return cookie
    return s


def save_site_entry(s, keywords_str):
    keywords = [k.strip().lower() for k in re.split(r"[,，;；\n\r]+", keywords_str or "") if k.strip()]
    old_id = s.get("_id")
    site_config["site_keywords"] = {
        k: v for k, v in site_config["site_keywords"].items()
        if not (isinstance(v, dict) and v.get("_id") == old_id)
    }
    for k in keywords:
        site_config["site_keywords"][k] = dict(s)
    save_site_config()


# ---------------- 浏览器凭证与 qB ----------------
def parse_browser_config(text):
    if not text or not text.strip():
        return "", None
    s = text.strip()
    cookie, ua = "", None
    if s.lower().startswith("curl "):
        for m in re.finditer(r"-H\s+['\"]([^'\"]+)['\"]", s):
            h = m.group(1)
            if h.lower().startswith("user-agent:"):
                ua = h.split(":", 1)[1].strip()
            elif h.lower().startswith("cookie:"):
                cookie = h.split(":", 1)[1].strip()
        if not cookie:
            m = re.search(r"-b\s+['\"]([^'\"]+)['\"]", s)
            if m:
                cookie = m.group(1)
    else:
        headers = {}
        for line in s.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        cookie = headers.get("cookie", "")
        ua = headers.get("user-agent", None)
        if not cookie and not ua:
            cookie = s
    return cookie, ua


def browser_headers(cookie=None, ua=None):
    h = {
        "User-Agent": ua or FIXED_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
    }
    if cookie and cookie.strip():
        h["Cookie"] = cookie.strip()
    return h


def qb_login():
    base = (qb_config.get("address") or "").rstrip("/")
    if not base:
        return False, "未配置 qB 地址"
    try:
        r = qb_session.post(base + "/api/v2/auth/login",
                            data={"username": qb_config.get("username", ""),
                                  "password": qb_config.get("password", "")}, timeout=15)
        ok = False
        if r.status_code == 200 and (r.text or "").strip().lower() in ("ok.", "ok", ""):
            ok = True
        elif r.status_code == 204 and len(qb_session.cookies) > 0:
            ok = True
        if ok:
            return True, "登录成功"
        qb_session.cookies.clear()
        return False, "登录失败(HTTP %s): %s" % (r.status_code, (r.text or "")[:80])
    except Exception as e:
        return False, "连接失败: %s" % e


def _download_torrent(link, cookie=None, ua=None):
    try:
        r = dl_session.get(link, headers=browser_headers(cookie, ua), timeout=30)
        if r.status_code != 200:
            return None, "HTTP %s" % r.status_code
        if "challenge" in (r.headers.get("Cf-Mitigated") or "").lower():
            return None, "Cloudflare 挑战"
        body = r.content
        if not body or len(body) < 100:
            return None, "种子内容为空"
        ct = (r.headers.get("Content-Type") or "").lower()
        name = "torrent.torrent"
        m = re.search(r'filename="?([^";]+)"?', r.headers.get("Content-Disposition") or "", re.I)
        if m:
            name = m.group(1)
        elif "bittorrent" in ct or link.lower().endswith(".torrent"):
            name = os.path.basename(urllib.parse.urlparse(link).path) or "torrent.torrent"
        return body, name
    except Exception as e:
        return None, "下载失败: %s" % e


def qb_add_torrent(link, savepath="", tags="", cookie=None, ua=None):
    global qb_session
    base = (qb_config.get("address") or "").rstrip("/")
    fields = {}
    if savepath:
        fields["savepath"] = savepath
    if tags:
        fields["tags"] = tags

    files = None
    if link.lower().startswith("magnet:"):
        data = dict(fields)
        data["urls"] = link
    else:
        body, name_or_err = _download_torrent(link, cookie, ua)
        if body is None:
            return False, name_or_err
        files = {"torrents": (name_or_err, body, "application/x-bittorrent")}
        data = fields

    for attempt in range(2):
        try:
            r = qb_session.post(base + "/api/v2/torrents/add", data=data, files=files, timeout=30)
            text = (r.text or "").strip().lower()
            success = False
            if r.status_code == 204:
                success = True
            elif r.status_code == 200:
                if text in ("ok", ""):
                    success = True
                elif text.startswith("{"):
                    try:
                        payload = r.json()
                        success = int(payload.get("success_count", 0) or 0) > 0 or \
                                  bool(payload.get("added_torrent_ids"))
                    except Exception:
                        success = False
            if success:
                return True, "ok"
            if r.status_code == 409:
                return True, "already_exists"
            if r.status_code in (401, 403):
                ok, msg = qb_login()
                if not ok:
                    return False, msg
                continue
            return False, "HTTP %s: %s" % (r.status_code, (r.text or "")[:120])
        except Exception as e:
            return False, "请求失败: %s" % e
    return False, "添加失败(会话重试后仍失败)"


# ---------------- 过滤 ----------------
def parse_keywords(text):
    if not text:
        return []
    out = []
    for p in re.split(r"[,，;；\n\r]+", str(text)):
        p = p.strip().strip('"\'“” ')
        if p:
            out.append(p.lower())
    return out


def match_keywords(title, keywords, mode="or"):
    if not keywords:
        return True
    low = (title or "").lower()
    hits = [kw in low for kw in keywords]
    return all(hits) if mode == "and" else any(hits)


RESOLUTION_KEYWORDS = {
    "2160p": ["2160p", "4k", "uhd"],
    "4k": ["2160p", "4k", "uhd"],
    "1080p": ["1080p", "1080i"],
    "720p": ["720p"],
    "1080i": ["1080i", "1080p"],
    "sd": ["480p", "576p", "sd"],
}


def detail_size_gb(html_text):
    raw = html_text or ""
    clean = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    text = html.unescape(clean)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text)
    patterns = [
        r"(?:大小|体积|种子大小)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(GB|GiB|G|MB|MiB|M|TB)\b",
        r"\bSize\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(GB|GiB|G|MB|MiB|M|TB)\b",
        r"(\d+(?:\.\d+)?)\s*(GB|GiB)\b",
    ]
    m = None
    for p in patterns:
        m = re.search(p, text, re.I)
        if m:
            break
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).upper()
    if unit.startswith("T"):
        return val * 1024
    if unit.startswith("M"):
        return val / 1024
    return val


def detail_matches_filter(title, size_gb, site):
    inc = parse_keywords(site.get("filter_include"))
    exc = parse_keywords(site.get("filter_exclude"))
    res = [x.strip().lower() for x in (site.get("filter_resolution") or "").split(",") if x.strip()]
    try:
        smin = float(site.get("filter_size_min") or 0)
    except (TypeError, ValueError):
        smin = 0
    try:
        smax = float(site.get("filter_size_max") or 0)
    except (TypeError, ValueError):
        smax = 0
    if not (inc or exc or res or smin or smax):
        return True, ""

    low = (title or "").lower()
    if inc and not match_keywords(title, inc, site.get("filter_include_mode", "or")):
        mode = "全部" if site.get("filter_include_mode") == "and" else "任一"
        return False, "未命中包含关键词(%s): %s" % (mode, ",".join(inc))
    if exc and match_keywords(title, exc, site.get("filter_exclude_mode", "or")):
        mode = "全部" if site.get("filter_exclude_mode") == "and" else "任一"
        return False, "命中排除关键词(%s): %s" % (mode, ",".join(exc))
    if res:
        wanted = set()
        for r in res:
            wanted.update(RESOLUTION_KEYWORDS.get(r, [r]))
        if not any(k in low for k in wanted):
            return False, "分辨率不符(要求: %s)" % "/".join(res)
    if smin or smax:
        if size_gb is None:
            return False, "大小未知,无法按 %s~%sGB 过滤" % (smin or 0, smax or "∞")
        if smin and size_gb < smin:
            return False, "大小 %.1fGB 小于下限 %.1fGB" % (size_gb, smin)
        if smax and size_gb > smax:
            return False, "大小 %.1fGB 大于上限 %.1fGB" % (size_gb, smax)
    return True, ""


# ---------------- 链接工具 ----------------
def link_torrent_id(link):
    if not link:
        return ""
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
        for key in ("id", "tid", "torrent", "topic"):
            if qs.get(key) and qs[key][0]:
                return str(qs[key][0])
    except Exception:
        pass
    m = re.search(r"[?&]id=(\d+)", link)
    if m:
        return m.group(1)
    m = re.search(r"[?&]par=([A-Za-z0-9+/=]+)", link)
    if m:
        try:
            import base64 as _b64
            dec = _b64.b64decode(m.group(1) + "==").decode("utf-8", errors="replace")
            dm = re.search(r"v{0,3}(\d{4,})", dec)
            if dm:
                return dm.group(1)
        except Exception:
            pass
    m = re.search(r"/(?:t|dl|details|topic)/(\d+)", link, re.I)
    return m.group(1) if m else ""


def is_direct_download(url):
    try:
        p = urllib.parse.urlparse(url)
        path = p.path.lower()
        if "/dl/" in path or "download.php" in path or path.endswith(".torrent"):
            return True
        if "downhash" in p.query.lower():
            return True
    except Exception:
        pass
    return False


def is_ttg_site(url):
    return "totheglory.im" in (url or "").lower()


def detail_url_for(url, tid):
    try:
        p = urllib.parse.urlparse(url)
    except Exception:
        return None
    if not tid:
        return None
    origin = "%s://%s" % (p.scheme, p.netloc)
    path = p.path.lower()
    if is_ttg_site(url):
        return origin + "/t/%s/" % tid
    if "/t/" in path or "details.php" in path:
        return url
    if "download.php" in path or "downhash" in p.query.lower():
        return origin + "/details.php?id=%s" % tid
    return None


def detail_download_link(html_text, detail_url):
    raw = html_text or ""
    links = re.findall(r'href=["\']([^"\']*download\.php[^"\']*)["\']', raw, re.I)
    candidates = []
    for lk in links:
        lk = html.unescape(lk)
        if "downhash" in lk.lower():
            candidates.insert(0, lk)
        else:
            candidates.append(lk)
    if not candidates:
        m = re.search(r'(?:https?://[^\s"\'<>]+)?download\.php\?[^\s"\'<>]*downhash=[^\s"\'<>]+', raw, re.I)
        if m:
            candidates = [html.unescape(m.group(0))]
    if not candidates:
        dl_links = re.findall(r'href=["\']([^"\']*?/dl/\d+/[^"\']*)["\']', raw, re.I)
        dl_links = [html.unescape(x) for x in dl_links if "/zip/" not in x.lower()]
        dl_links.sort(key=lambda x: len(re.search(r"/dl/\d+/([^/?#]+)", x).group(1))
                      if re.search(r"/dl/\d+/([^/?#]+)", x) else 0, reverse=True)
        candidates = dl_links
    if not candidates:
        return None
    return urllib.parse.urljoin(detail_url, candidates[0])


def match_site(url):
    try:
        host = urllib.parse.urlparse(url.strip()).netloc.lower().split(":")[0]
        if host.startswith("www."):
            host = host[4:]
    except Exception:
        host = ""
    for keyword, s in site_config["site_keywords"].items():
        if not isinstance(s, dict):
            continue
        k = keyword.lower()
        if k and (k in url.lower() or k in host):
            return s, "站点匹配(%s)" % keyword
    return None, "未找到匹配站点(域名: %s)" % (host or "无")


# ---------------- 元数据解析（对齐 emrcp） ----------------
def _html_to_text(fragment, keep_lines=False):
    s = fragment or ""
    if keep_lines:
        s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\u3000]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def _clean_intro(fragment):
    s = fragment or ""
    s = re.sub(r"<fieldset\b.*?</fieldset>", "", s, flags=re.S | re.I)
    s = re.sub(r"<(img|script|style)\b[^>]*>.*?</\1>", "", s, flags=re.S | re.I)
    s = re.sub(r"<img\b[^>]*/?>", "", s, flags=re.I)
    text = _html_to_text(s, keep_lines=True)
    lines = [ln.strip() for ln in text.split("\n")]
    hit, kept = False, []
    for ln in lines:
        if not ln:
            continue
        if ln.startswith("◎"):
            hit = True
        if hit:
            kept.append(ln)
    return "\n".join(kept if kept else [ln for ln in lines if ln])[:3000]


def ttg_intro_from_page(raw):
    m = re.search(r"<div id=['\"]kt_d['\"]>(.*?)(?=<div id=['\"]kt_|</table>\s*</td>)",
                  raw or "", re.S | re.I)
    if not m:
        return ""
    text = _html_to_text(m.group(1), keep_lines=True)
    lines = [ln.rstrip() for ln in text.split("\n")]
    noise = (r"^(?:本种子|类型影视|类型电影|NFO|尺寸|文件数|字幕|上传者|"
             r"IMDb\s*\d|其它版本|更多其他版本|\$\()")
    start = None
    for i, ln in enumerate(lines):
        if ln.strip().startswith("◎"):
            start = i
            break
    if start is not None:
        picked = []
        for ln in lines[start:]:
            t = ln.strip()
            if not t:
                continue
            if re.match(noise, t):
                break
            picked.append(t)
        if picked:
            return "\n".join(picked)[:3000]
    plot_start = None
    for i, ln in enumerate(lines):
        if re.match(r"^\s*Quote:\s*\.?Plot\b", ln, re.I) or re.match(r"^\s*\.?Plot\b", ln, re.I):
            plot_start = i + 1
            break
    if plot_start is not None:
        picked = []
        for ln in lines[plot_start:]:
            if re.match(r"^\s*\.[A-Za-z]", ln) or re.match(
                    r"^\s*TAGLiNE|GENRE|iMDb|RELEASE|SOURCE|RUNTiME|ViDEO|AUDiO|SUBTiTLES|CHAPTERS|x265",
                    ln, re.I):
                break
            if ln.strip():
                picked.append(ln.strip())
        if picked:
            return "\n".join(picked).strip()[:3000]
    return "\n".join(ln.strip() for ln in lines if ln.strip() and
                     not re.match(r"^Quote:\s*$", ln.strip()))[:3000]


def _ttg_title_from_h1(raw):
    m = re.search(r"<h1[^>]*>(.*?)</h1>", raw or "", re.S | re.I)
    if not m:
        return "", ""
    full = _html_to_text(m.group(1)).replace("\xa0", " ")
    if "[" in full:
        title = full.split("[", 1)[0].strip()
        rest = full.split("[", 1)[1]
        end = rest.find("]")
        if end >= 0:
            subtitle = "[" + rest[:end] + "]"
            tail = rest[end + 1:].strip()
            if tail:
                subtitle += " " + tail
        else:
            subtitle = "[" + rest.strip()
    else:
        title, subtitle = full.strip(), ""
    title = re.sub(r"\s+\d+(?:\.\d+)?\s*(?:GB|GiB|MB|MiB)\s*$", "", title, flags=re.I).strip()
    return title, subtitle


def clean_genre(text):
    s = re.sub(r"(?:全选|全不选|-->|类型\s*[:：]|种子详情|Powered by)", "", text or "")
    s = re.sub(r"[\s,/|、]+", " ", s).strip(" :：,，/|-")
    return s[:200]


def clean_meta_title(text):
    s = _html_to_text(text)
    for part in re.split(r"[|｜/]|::|\"", s):
        p = part.strip(" ::\"'")
        if not p or len(p) > 60:
            continue
        if _UI_NOISE.search(p) or _RELEASE_NOISE.search(p):
            continue
        return p
    return ""


def extract_douban_block(html):
    m = re.search(r"id=['\"]doubaninfo['\"].*?</(?:div|table)>", html or "", re.S | re.I)
    if m:
        return m.group(0)
    m = re.search(r"豆瓣(?:信息|简介|资料).{0,200}?(?:年代|片名|类别|剧情概要)", html or "", re.S | re.I)
    if m:
        return html[max(0, m.start() - 200):m.start() + 6000]
    return ""


def _extract_after_label(html_text, labels):
    for lab in labels:
        m = re.search(
            r"<(?:td|div|th|span)[^>]*>\s*(?:<[^>]*>\s*)*%s\s*(?:</[^>]*>\s*)*"
            r"</(?:td|div|th|span)>\s*<(?:td|div|span)[^>]*>(.*?)</(?:td|div|span)>"
            % lab, html_text, re.S | re.I)
        if m:
            return _html_to_text(m.group(1))
        m = re.search(r"%s\s*[:：]\s*([^\n<]{1,200})" % lab, _html_to_text(html_text), re.I)
        if m:
            return m.group(1).strip()
    return ""


def parse_html_extra(html, url):
    extra = {"Year": "无", "OriginalTitle": "无", "Genre": "无", "Overview": "无"}
    try:
        block = extract_douban_block(html)
        if block:
            ym = re.search(r"年代\s*[:：]?\s*((?:19|20)\d{2})", _html_to_text(block))
            if ym:
                extra["Year"] = ym.group(1)
            om = re.search(r"(?:原名|片名)\s*[:：]?\s*</span>\s*<span[^>]*>(.*?)</span>", block, re.S | re.I)
            if om:
                extra["OriginalTitle"] = _html_to_text(om.group(1))[:200]
            gm = re.search(r"(?:类别|类型)\s*[:：]?\s*</span>\s*<span[^>]*>(.*?)</span>", block, re.S | re.I)
            if gm:
                extra["Genre"] = clean_genre(_html_to_text(gm.group(1)))
            pm = re.search(r"(?:剧情概要|剧情简介|简介)\s*[:：]?\s*</span>\s*<span[^>]*>(.*?)</span>",
                           block, re.S | re.I)
            if pm:
                extra["Overview"] = re.sub(r"\s+", " ", _html_to_text(pm.group(1)))[:3000]

        if extra["Year"] == "无":
            ym = re.search(r"(?:年份|年代|Year)\s*[:：]\s*((?:19|20)\d{2})\b",
                           _html_to_text(html), re.I)
            if ym:
                extra["Year"] = ym.group(1)
        if extra["OriginalTitle"] == "无":
            val = _extract_after_label(html, ["原名", "OriginalTitle", "Original Title"])
            if val:
                extra["OriginalTitle"] = val[:200]
        if extra["Genre"] == "无":
            val = _extract_after_label(html, ["类型", "类别", "分类", "Genre"])
            if val:
                extra["Genre"] = clean_genre(val)
        if extra["Overview"] == "无":
            intro = ttg_intro_from_page(html) if is_ttg_site(url) else ""
            if not intro:
                intro = _extract_after_label(html, ["剧情简介", "内容介绍", "影片简介", "简介"])
            if intro:
                extra["Overview"] = re.sub(r"\s+", " ", intro)[:3000]
    except Exception:
        pass
    for k, v in extra.items():
        if not v or v == "无":
            extra[k] = "无"
    return extra


def parse_detail_metadata(html_text, url):
    raw = html_text or ""
    text = html.unescape(raw)

    imdb_id = "No_IMDb"
    m = re.search(r"title/(tt\d{5,})", text, re.I)
    if m:
        imdb_id = m.group(1)
    else:
        m = re.search(r"data-imdbid=['\"]?(\d{5,})", text, re.I)
        if m:
            imdb_id = "tt" + m.group(1)
    if imdb_id == "No_IMDb":
        mi = re.search(r"id=['\"]mediainfo-raw['\"].*?</code>", raw, re.I | re.S)
        scope = mi.group(0) if mi else raw
        m = re.search(r"^[ \t]*IMDB[ \t]*[:：][ \t]*(tt\d{5,})\b", scope, re.I | re.M)
        if m:
            imdb_id = m.group(1)

    douban_id = "No_Douban"
    m = re.search(r"douban\.com/subject/(\d+)", text, re.I)
    if m:
        douban_id = "豆瓣号-" + m.group(1)
    else:
        m = re.search(r"data-doubanid=['\"]?(\d+)", text, re.I)
        if m:
            douban_id = "豆瓣号-" + m.group(1)

    title, subtitle, intro = "", "", ""
    if is_ttg_site(url):
        title, subtitle = _ttg_title_from_h1(raw)
        intro = ttg_intro_from_page(raw)
    else:
        m = re.search(r"<title[^>]*>(.*?)</title>", raw, re.S | re.I)
        if m:
            title = _html_to_text(m.group(1))
            title = re.sub(r"\s*-\s*Powered by NexusPHP\s*$", "", title, flags=re.I)
            title = re.sub(r"^UBits\s*::\s*种子详情\s*[\"“']?\s*", "", title, flags=re.I)
            title = title.strip(' "\u201c\u201d')
        if not title:
            m = re.search(r"<h1[^>]*>(.*?)</h1>", raw, re.S | re.I)
            if m:
                title = _html_to_text(m.group(1))
        subtitle = _extract_after_label(raw, ["副标题", "译名", "片名"])
        if not intro:
            if is_ttg_site(url):
                intro = ttg_intro_from_page(raw)
            else:
                m = re.search(r'<(?:div|td)[^>]*(?:id|class)=["\']?[^"\']*(?:descr|intro)[^"\']*["\']?[^>]*>(.*?)</(?:div|td)>',
                              raw, re.S | re.I)
                if m:
                    intro = _clean_intro(m.group(1))

    title = re.sub(r"\s+", " ", title).strip()
    subtitle = re.sub(r"\s+", " ", subtitle).strip()
    if not title:
        title = "未找到标题"
    if "种子详情" in title or "::" in title:
        clean_title = ""
        block = extract_douban_block(raw)
        if block:
            dm = re.search(r"<span[^>]*>\s*片名\s*[:：]?\s*</span>\s*<span[^>]*>(.*?)</span>",
                           block, re.S | re.I)
            if dm:
                clean_title = clean_meta_title(_html_to_text(dm.group(1)))
        if not clean_title:
            for part in re.split(r"[|｜/]", subtitle):
                clean_title = clean_meta_title(part)
                if clean_title:
                    break
        if clean_title:
            title = clean_title
    return {
        "title": title,
        "subtitle": subtitle or "无副标题",
        "imdb_id": imdb_id,
        "douban_id": douban_id,
        "intro": intro[:3000],
    }


def build_savepath(site, tid, imdb_id, douban_id, url=""):
    base = (site.get("savepath") or qb_config.get("download_base_path") or
            DEFAULT_QB_CONFIG["download_base_path"]).strip().rstrip("/\\")
    site_name = (site.get("name") or "Site").strip()
    prefix = re.sub(r'[<>:"/\\|?*]', "", site_name).strip() or "Site"
    if imdb_id != "No_IMDb":
        id_tag = imdb_id
    elif "hhclub" in (site_name + " " + (site.get("hostname") or "") + " " + url).lower():
        id_tag = ("豆瓣号_" + douban_id.replace("豆瓣号-", "")) if douban_id != "No_Douban" else "NoDouban"
    else:
        id_tag = "No_IMDb"
    pattern = (site.get("dir_pattern") or "").strip()
    if pattern:
        folder = (pattern.replace("{id}", tid).replace("{ID}", tid)
                  .replace("{imdb}", id_tag).replace("{site}", prefix))
    else:
        folder = "%s_%s_%s" % (prefix, tid, id_tag)
    folder = re.sub(r'[<>:"/\\|?*]', "", folder).strip() or ("%s_%s_%s" % (prefix, tid, id_tag))
    return os.path.join(base, folder)


def ensure_dir(path):
    if not path or os.path.exists(path):
        return
    try:
        missing = []
        cur = os.path.abspath(path)
        while cur and not os.path.exists(cur):
            missing.append(cur)
            parent = os.path.dirname(cur)
            if parent == cur:
                break
            cur = parent
        os.makedirs(path, exist_ok=True)
        if hasattr(os, "geteuid") and os.geteuid() == 0 and os.path.isdir(EMRCP_HOME):
            st = os.stat(EMRCP_HOME)
            home = os.path.abspath(EMRCP_HOME)
            for d in reversed(missing):
                if d == home or not d.startswith(home + os.sep):
                    continue
                _chown_to_home(d, st, 0o755)
    except Exception:
        pass


def save_metadata_txt(savepath, tid, site_name, title, subtitle, imdb_id, douban_id, extra):
    if not savepath:
        return False, "无下载目录"
    base = subtitle if subtitle not in ("", "无", "无副标题", None) else (title or "metadata")
    cleaned = re.sub(r'[<>:"/\\|?*]', "", base)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().replace(" ", "_")[:70] or "metadata"
    lines = [
        "Title: %s" % title,
        "Subtitle: %s" % (subtitle if subtitle not in ("", "无", "无副标题", None) else "无"),
        "IMDb: %s" % (imdb_id if imdb_id != "No_IMDb" else "无"),
        "IMDb链接: %s" % ("https://www.imdb.com/title/%s" % imdb_id if imdb_id != "No_IMDb" else "无"),
        "豆瓣ID: %s" % (douban_id.replace("豆瓣号-", "") if douban_id != "No_Douban" else "无"),
        "豆瓣链接: %s" % ("https://movie.douban.com/subject/%s" % douban_id.replace("豆瓣号-", "")
                          if douban_id != "No_Douban" else "无"),
        "Year: %s" % extra.get("Year", "无"),
        "OriginalTitle: %s" % extra.get("OriginalTitle", "无"),
        "Genre: %s" % extra.get("Genre", "无"),
        "Overview: %s" % extra.get("Overview", "无"),
        "Site: %s" % site_name,
        "Torrent ID: %s" % tid,
    ]
    content = "\n".join(lines) + "\n"
    written = []
    targets = [savepath, (qb_config.get("metadata_save_path") or "").strip()]
    for directory in targets:
        if not directory:
            continue
        try:
            ensure_dir(directory)
            file_name = cleaned + ".txt"
            max_name = 251 - len(directory) - 5
            if max_name < 1:
                continue
            if len(file_name) > max_name:
                file_name = cleaned[:max(1, max_name - 4)] + ".txt"
            path = os.path.join(directory, file_name)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            os.chmod(path, 0o644)
            if hasattr(os, "geteuid") and os.geteuid() == 0 and os.path.isdir(EMRCP_HOME):
                _chown_to_home(path, os.stat(EMRCP_HOME))
            written.append(path)
        except Exception as e:
            add_log("WARN", "元数据保存失败[%s]: %s" % (directory, e))
    return bool(written), ", ".join(written)


# ---------------- 提交核心 ----------------
def parse_urls(text):
    urls = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        line = re.sub(r"^\d+[\.\)、]\s*", "", line)
        if line.lower().startswith("http"):
            urls.append(line)
    return urls


def guid_for_url(url):
    tid = link_torrent_id(url)
    if tid:
        try:
            host = urllib.parse.urlparse(url).netloc.lower().split(":")[0]
        except Exception:
            host = ""
        return "d:%s:%s" % (host, tid)
    return "d:" + url.split("?")[0]


def process_one(url):
    result = {"url": url, "site": "", "title": "", "imdb": "", "tags": "",
              "savepath": "", "status": "", "detail": ""}
    try:
        site, why = match_site(url)
        if not site:
            result.update(status="skip", detail=why)
            add_log("WARN", "跳过[%s]: %s" % (why, url[:70]))
            return result
        result["site"] = site.get("name") or "未命名站点"

        guid = guid_for_url(url)
        with state_lock:
            if guid in seen:
                result.update(status="skip", detail="已推送过(去重)")
                add_log("INFO", "已推送过,跳过: %s" % url[:70])
                return result

        ck, ua = parse_browser_config(site.get("cookie"))
        headers = browser_headers(ck, ua)
        direct = is_direct_download(url)
        tid = link_torrent_id(url) or ""
        detail_url = detail_url_for(url, tid)
        if not detail_url and not direct:
            detail_url = url
        dl = url if direct else None

        page = ""
        meta = {"title": "", "subtitle": "无副标题", "imdb_id": "No_IMDb",
                "douban_id": "No_Douban", "intro": ""}
        extra = {"Year": "无", "OriginalTitle": "无", "Genre": "无", "Overview": "无"}
        size_gb = None
        detail_ok = False
        if detail_url:
            try:
                r = detail_session.get(detail_url, headers=headers, timeout=25)
            except Exception as e:
                if not direct:
                    result.update(status="fail", detail="详情页请求失败: %s" % e)
                    add_log("WARN", "详情页请求失败: %s (%s)" % (url[:70], e))
                    return result
                add_log("WARN", "直链详情页请求失败: %s" % e)
                r = None
            if r is not None:
                ct = (r.headers.get("Cf-Mitigated") or "").lower()
                if r.status_code == 403:
                    msg = "详情页 HTTP 403，Cookie 可能失效或触发风控，请更新该站点 cURL"
                    if not direct:
                        result.update(status="fail", detail=msg)
                        add_log("WARN", "%s: %s" % (msg, url[:70]))
                        return result
                    add_log("WARN", "%s (直链继续尝试)" % msg)
                elif r.status_code == 200 and "challenge" not in ct:
                    if "totheglory.im" in detail_url:
                        r.encoding = "utf-8"
                    else:
                        r.encoding = r.apparent_encoding or r.encoding
                    page = r.text
                    meta = parse_detail_metadata(page, detail_url)
                    extra = parse_html_extra(page, detail_url)
                    size_gb = detail_size_gb(page)
                    detail_ok = True
                elif not direct:
                    msg = "详情页被拦截(HTTP %s, Cf=%s),请更新该站点 cURL" % (r.status_code, ct or "无")
                    result.update(status="fail", detail=msg)
                    add_log("WARN", "%s: %s" % (msg, url[:70]))
                    return result

        if direct and not detail_ok:
            add_log("WARN", "直链详情页元数据不可用,将用种子 id 作标题: %s" % url[:70])
        title = meta.get("title") or ("%s %s" % (site.get("name", ""), tid)).strip()
        meta["title"] = title
        result["title"] = title

        passed, reason = detail_matches_filter(title, size_gb, site)
        if not passed:
            result.update(status="filter", detail=reason)
            add_log("INFO", "已过滤,跳过[%s]: %s" % (reason, title[:40]))
            return result

        if not dl:
            dl = detail_download_link(page, detail_url or url)
            if not dl and tid:
                hostname = (site.get("hostname") or urllib.parse.urlparse(url).netloc).strip()
                passkey = (site.get("passkey") or "").strip()
                if passkey:
                    if is_ttg_site(url):
                        dl = "https://%s/dl/%s/%s" % (hostname, tid, passkey)
                    elif "hdhome.org" in hostname or "hdsky.me" in hostname:
                        pass
                    else:
                        dl = "https://%s/download.php?id=%s&passkey=%s" % (hostname, tid, passkey)
        if not dl:
            result.update(status="fail", detail="详情页未找到下载直链,可补充站点 passkey 或粘贴直链")
            add_log("WARN", "未找到下载直链: %s" % url[:70])
            return result

        tid = tid or link_torrent_id(dl) or ""
        if not tid:
            result.update(status="fail", detail="未提取到种子 ID")
            return result

        imdb_id = meta["imdb_id"]
        douban_id = meta["douban_id"]
        tags = imdb_id if imdb_id != "No_IMDb" else ""
        savepath = build_savepath(site, tid, imdb_id, douban_id, url)
        result.update(imdb=imdb_id, tags=tags or "无", savepath=savepath)

        ok, msg = qb_add_torrent(dl, savepath, tags, ck, ua)
        if not ok:
            result.update(status="fail", detail="推送失败: %s" % msg)
            add_log("ERROR", "推送失败[%s] %s: %s" % (site.get("name"), title[:40], msg))
            return result

        add_log("OK", "[%s → %s] tag=%s | %s" % (site.get("name"), savepath, tags or "无", title[:40]))
        site_label = site.get("name") or "Site"
        wok, wmsg = save_metadata_txt(savepath, tid, site_label, title,
                                      meta["subtitle"], imdb_id, douban_id, extra)
        if wok:
            add_log("INFO", "元数据已保存: %s" % wmsg)
        else:
            add_log("WARN", "元数据保存失败: %s" % wmsg)

        with state_lock:
            seen.add(guid)
        persist_seen()
        result.update(status="ok", detail="已推送 → %s" % savepath)
        return result
    except Exception as e:
        result.update(status="fail", detail="异常: %s" % e)
        add_log("ERROR", "处理异常 %s: %s" % (url[:60], e))
        return result


def submit_batch_worker(text):
    global submitting
    try:
        urls = parse_urls(text)
        with state_lock:
            results.clear()
        interval = int(prefs.get("interval_sec", 5) or 0)
        add_log("INFO", "批量提交开始,共 %d 个地址,间隔 %d 秒" % (len(urls), interval))
        okc = 0
        for i, url in enumerate(urls):
            if i > 0 and interval > 0:
                time.sleep(interval)
            r = process_one(url)
            add_result(r)
            if r.get("status") == "fail":
                append_failed_url(r.get("url"))
            if r.get("status") == "ok":
                okc += 1
        add_log("INFO", "批量提交完成: %d/%d 成功" % (okc, len(urls)))
    finally:
        with state_lock:
            submitting = False


# ---------------- 路由 ----------------
@app.route("/")
def index():
    return render_template("index.html", token_required=bool(WEB_TOKEN),
                           user=auth["username"] if auth else "")


@app.route("/api/config")
def api_config():
    return jsonify({"qb": qb_config, "prefs": prefs,
                    "sites": sites_as_list(),
                    "token_required": bool(WEB_TOKEN)})


@app.route("/api/logs")
def api_logs():
    with state_lock:
        return jsonify({"logs": list(logs)})


@app.route("/api/results")
def api_results():
    with state_lock:
        return jsonify({"results": list(results), "submitting": submitting})


@app.route("/api/status")
def api_status():
    with state_lock:
        return jsonify({
            "submitting": submitting,
            "site_count": len(sites_as_list()),
            "seen_count": len(seen),
            "failed_count": len(load_failed_urls()),
            "last_log": logs[-1]["msg"] if logs else "",
        })


@app.route("/api/config/qb", methods=["POST"])
def api_set_qb():
    d = request.get_json(force=True) or {}
    for k in ("address", "username", "password", "tmdb_api_key",
              "download_base_path", "metadata_save_path", "bdmv_mode", "archive_dir"):
        if k in d:
            qb_config[k] = str(d.get(k) or "").strip()
    if qb_config.get("address"):
        qb_config["address"] = qb_config["address"].rstrip("/")
    if qb_config.get("bdmv_mode") not in ("skip", "pack"):
        qb_config["bdmv_mode"] = "skip"
    qb_config["archive_dir"] = qb_config.get("archive_dir", "").rstrip("/")
    if qb_config["archive_dir"] and not qb_config["archive_dir"].startswith("/"):
        qb_config["archive_dir"] = ""
    save_qb_config()
    return jsonify({"ok": True})


@app.route("/api/config/interval", methods=["POST"])
def api_set_interval():
    d = request.get_json(force=True) or {}
    try:
        v = max(0, int(d.get("interval_sec")))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "msg": "间隔必须是整数秒"})
    prefs["interval_sec"] = v
    save_prefs()
    return jsonify({"ok": True, "interval_sec": v})


@app.route("/api/test/qb", methods=["POST"])
def api_test_qb():
    ok, msg = qb_login()
    return jsonify({"ok": ok, "msg": msg})


@app.route("/api/links-file", methods=["GET"])
def api_links_file():
    try:
        if not os.path.isfile(LINKS_PATH):
            return jsonify({"ok": False, "msg": "links.txt 不存在: %s" % LINKS_PATH})
        with open(LINKS_PATH, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()
        return jsonify({"ok": True, "text": text})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@app.route("/api/site", methods=["POST"])
def api_add_site():
    d = request.get_json(force=True) or {}
    s = normalize_site(d)
    keywords = str(d.get("keywords") or "").strip()
    if not s["name"] or not keywords:
        return jsonify({"ok": False, "msg": "站点名称与关键词必填"})
    save_site_entry(s, keywords)
    return jsonify({"ok": True, "site": s})


@app.route("/api/site/<sid>", methods=["POST"])
def api_edit_site(sid):
    d = request.get_json(force=True) or {}
    current = next((dict(v) for v in site_config["site_keywords"].values()
                    if isinstance(v, dict) and v.get("_id") == sid), None)
    if not current:
        return jsonify({"ok": False, "msg": "未找到站点"})
    merged = dict(current)
    for k in ("name", "hostname", "cookie", "passkey", "savepath", "dir_pattern",
              "filter_include", "filter_include_mode", "filter_exclude",
              "filter_exclude_mode", "filter_size_min", "filter_size_max", "filter_resolution"):
        if k in d:
            merged[k] = str(d.get(k) or "").strip()
    s = normalize_site(merged)
    s["_id"] = sid
    keywords = str(d.get("keywords") or "").strip()
    if not s["name"] or not keywords:
        return jsonify({"ok": False, "msg": "站点名称与关键词必填"})
    save_site_entry(s, keywords)
    return jsonify({"ok": True, "site": s})


@app.route("/api/site/<sid>", methods=["DELETE"])
def api_del_site(sid):
    site_config["site_keywords"] = {
        k: v for k, v in site_config["site_keywords"].items()
        if not (isinstance(v, dict) and v.get("_id") == sid)
    }
    save_site_config()
    return jsonify({"ok": True})


@app.route("/api/submit", methods=["POST"])
def api_submit():
    global submitting
    d = request.get_json(force=True) or {}
    text = d.get("text", "")
    if not parse_urls(text):
        return jsonify({"ok": False, "msg": "没有可提交的地址(需 http 开头,一行一个)"})
    with state_lock:
        if submitting:
            return jsonify({"ok": False, "msg": "上一批还在处理中,请稍候"})
        submitting = True
    threading.Thread(target=submit_batch_worker, args=(text,), daemon=True).start()
    return jsonify({"ok": True, "msg": "已开始提交"})


@app.route("/api/seen/clear", methods=["POST"])
def api_clear_seen():
    global seen
    with state_lock:
        seen = set()
    persist_seen()
    add_log("INFO", "已清空去重记录")
    return jsonify({"ok": True})


@app.route("/api/seen/remove", methods=["POST"])
def api_remove_seen():
    d = request.get_json(force=True) or {}
    raw = d.get("urls") or ([d.get("url")] if d.get("url") else [])
    guids = set()
    for item in raw:
        u = str(item or "").strip()
        if u:
            guids.add(guid_for_url(u))
    removed = 0
    with state_lock:
        for g in guids:
            if g in seen:
                seen.remove(g)
                removed += 1
    if removed:
        persist_seen()
        add_log("INFO", "已选择性解除去重 %d 条" % removed)
    return jsonify({"ok": True, "removed": removed})


@app.route("/api/failed")
def api_failed():
    urls = load_failed_urls()
    return jsonify({"urls": urls, "text": "\n".join(urls), "count": len(urls)})


@app.route("/api/failed/clear", methods=["POST"])
def api_clear_failed():
    clear_failed_urls()
    add_log("INFO", "已清空失败归档")
    return jsonify({"ok": True})


def single_instance_guard(host, port):
    if host not in ("127.0.0.1", "localhost", "::1"):
        return True
    s = socket.socket()
    s.settimeout(0.3)
    try:
        s.connect((host, port))
        busy = True
    except OSError:
        busy = False
    finally:
        s.close()
    if busy:
        print("emrcp-web 已在运行: http://%s:%d" % (host, port))
        return False
    return True


if __name__ == "__main__":
    if HOST not in ("127.0.0.1", "localhost", "::1") and not WEB_TOKEN:
        print("监听非本机地址时必须设置 EMRCP_WEB_TOKEN 访问口令，已退出")
        sys.exit(1)
    if not single_instance_guard(HOST, PORT):
        sys.exit(0)
    add_log("INFO", "emrcp-web 已启动: http://%s:%d" % (HOST, PORT))
    app.run(host=HOST, port=PORT, debug=False, threaded=True)
