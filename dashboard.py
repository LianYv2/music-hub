import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from common import (
    BASE_DIR,
    SCHED_STATE_PATH,
    STATE_PATH,
    atomic_write_json,
    clean_music_u,
    get_backup_dir,
    get_log_dir,
    load_cfg,
    load_json_safe,
    save_cfg,
)
from platforms.netease import NeteasePlatform
from targets.lx import LxServerTarget

HOST = os.environ.get("DASHBOARD_HOST", "127.0.0.1")
PORT = int(os.environ.get("DASHBOARD_PORT", "9528"))
INDEX_HTML = BASE_DIR / "web" / "index.html"

job_lock = threading.Lock()
job_state = {
    "running": False,
    "name": "",
    "started_at": "",
    "finished_at": "",
    "ok": None,
    "output": "",
}

sched_lock = threading.Lock()
sched_runtime = {
    "last_daily_date": "",
    "last_daily_attempt_ts": 0.0,
    "last_bi_ts": 0.0,
    "last_daily_ok": None,
    "last_bi_ok": None,
    "last_note": "等待检查...",
}


def load_sched_state():
    st = load_json_safe(SCHED_STATE_PATH, {})
    with sched_lock:
        for k in ("last_daily_date", "last_daily_attempt_ts", "last_bi_ts", "last_daily_ok", "last_bi_ok"):
            if k in st:
                sched_runtime[k] = st[k]


def persist_sched_state():
    with sched_lock:
        data = {k: sched_runtime[k] for k in ("last_daily_date", "last_daily_attempt_ts", "last_bi_ts", "last_daily_ok", "last_bi_ok")}
    atomic_write_json(SCHED_STATE_PATH, data)


def get_log_files(cfg: dict) -> dict[str, Path]:
    ld = get_log_dir(cfg)
    return {
        "bi_sync": ld / "bi_sync.log",
        "daily_sync": ld / "daily_sync.log",
        "lxserver": ld / "lxserver.log",
        "ncm_api": ld / "ncm-api.log",
        "dashboard": ld / "dashboard.log",
    }


def url_reachable(url: str, timeout: float = 0.8) -> bool:
    u = urlparse(url)
    host = u.hostname or "127.0.0.1"
    port = u.port or (443 if u.scheme == "https" else 80)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def mask_secret(s: str) -> str:
    if not s:
        return "未配置"
    if len(s) <= 10:
        return s[:2] + "***"
    return f"{s[:6]}...{s[-4:]}"


def get_tasks_info() -> list[dict]:
    if os.name != "nt":
        return []
    ps_cmd = (
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
        "Get-ScheduledTask -TaskName 'MusicHub-*' -ErrorAction SilentlyContinue | "
        "ForEach-Object { "
        "  $i = Get-ScheduledTaskInfo -TaskName $_.TaskName -ErrorAction SilentlyContinue; "
        "  [pscustomobject]@{ "
        "    name = $_.TaskName; "
        "    state = $_.State.ToString(); "
        "    lastRun = if ($i -and $i.LastRunTime -and $i.LastRunTime.Year -gt 2000) { $i.LastRunTime.ToString('MM-dd HH:mm:ss') } else { '-' }; "
        "    nextRun = if ($i -and $i.NextRunTime -and $i.NextRunTime.Year -gt 2000) { $i.NextRunTime.ToString('MM-dd HH:mm:ss') } else { '-' } "
        "  } "
        "} | ConvertTo-Json -Compress"
    )
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps_cmd],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=10, creationflags=flags,
        )
        raw = (r.stdout or "").strip()
        if not raw:
            return []
        data = json.loads(raw)
        return data if isinstance(data, list) else [data]
    except Exception:
        return []


def check_ncm_account(music_u_override: str | None = None) -> dict:
    cfg = load_cfg()
    ncm_cfg = cfg.get("ncm") or {}
    api = str(ncm_cfg.get("api_base") or "http://127.0.0.1:3000").rstrip("/")
    mu = music_u_override if music_u_override is not None else str(ncm_cfg.get("music_u") or "")
    if not mu:
        return {"ok": False, "message": "未配置 MUSIC_U（请点击「扫码登录」）"}
    try:
        return NeteasePlatform(api, mu).get_account_info()
    except Exception as e:
        return {"ok": False, "message": str(e)}


def read_log_tail(key: str, lines: int = 200) -> str:
    path = get_log_files(load_cfg()).get(key)
    if not path or not path.exists():
        return f"日志文件尚不存在：{path}"
    try:
        return "\n".join(path.read_text("utf-8", errors="replace").splitlines()[-lines:])
    except Exception as e:
        return f"读取日志失败：{e}"


def run_python_job_sync(name: str, args: list[str], log_key: str | None = None, trigger: str = "手动") -> tuple[bool, str]:
    with job_lock:
        if job_state["running"]:
            return False, f"当前已有任务正在执行：{job_state['name']}"
        job_state.update({
            "running": True,
            "name": f"{name}（{trigger}）",
            "started_at": time.strftime("%H:%M:%S"),
            "finished_at": "",
            "ok": None,
            "output": f"正在执行：{name}...",
        })

    cfg = load_cfg()
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [sys.executable, *args], cwd=str(BASE_DIR), env=env,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=360, creationflags=flags,
        )
        out = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
        ok = proc.returncode == 0
    except Exception as e:
        out, ok = f"执行异常：{e}", False

    if log_key and "--dry-run" not in args:
        lf = get_log_files(cfg).get(log_key)
        if lf:
            try:
                with lf.open("a", encoding="utf-8") as f:
                    f.write(f"\n==== {time.strftime('%Y-%m-%d %H:%M:%S')} [{trigger}] ====\n{out}\n")
            except Exception:
                pass

    with job_lock:
        job_state.update({
            "running": False,
            "finished_at": time.strftime("%H:%M:%S"),
            "ok": ok,
            "output": out,
        })
    return ok, out


def start_python_job_bg(name: str, args: list[str], log_key: str | None = None) -> tuple[bool, str]:
    with job_lock:
        if job_state["running"]:
            return False, f"当前已有任务正在执行：{job_state['name']}"
    threading.Thread(target=run_python_job_sync, args=(name, args, log_key, "控制台"), daemon=True).start()
    return True, "已启动"


def scheduler_loop():
    """内置定时调度器：开机补拉日推 + 按间隔双向同步"""
    time.sleep(12)
    while True:
        try:
            cfg = load_cfg()
            sc = cfg.get("scheduler") or {}
            enabled = bool(sc.get("enabled", True))
            daily_time = str(sc.get("daily_time") or "07:00")
            bi_interval = max(5, int(sc.get("bi_interval_minutes") or 20))
            mu = str((cfg.get("ncm") or {}).get("music_u") or "").strip()
            lx_pwd = str((cfg.get("lx") or {}).get("password") or "").strip()

            if not enabled:
                with sched_lock:
                    sched_runtime["last_note"] = "内置调度已关闭"
                time.sleep(20)
                continue

            if not mu or not lx_pwd:
                with sched_lock:
                    sched_runtime["last_note"] = "等待完成连接与扫码登录"
                time.sleep(20)
                continue

            lx_url = str((cfg.get("lx") or {}).get("api_base") or "http://127.0.0.1:9527")
            ncm_url = str((cfg.get("ncm") or {}).get("api_base") or "http://127.0.0.1:3000")
            if not (url_reachable(lx_url) and url_reachable(ncm_url)):
                with sched_lock:
                    sched_runtime["last_note"] = "等待 lxserver / ncm-api 就绪..."
                time.sleep(15)
                continue

            today, now_hm, now_ts = time.strftime("%Y-%m-%d"), time.strftime("%H:%M"), time.time()
            with sched_lock:
                last_daily_date = sched_runtime["last_daily_date"]
                last_daily_attempt = sched_runtime["last_daily_attempt_ts"]
                last_bi_ts = sched_runtime["last_bi_ts"]

            if now_hm >= daily_time and last_daily_date != today and (now_ts - last_daily_attempt > 1800):
                with sched_lock:
                    sched_runtime["last_daily_attempt_ts"] = now_ts
                    sched_runtime["last_note"] = "正在自动拉取每日推荐..."
                ok, _ = run_python_job_sync("每日推荐", [str(BASE_DIR / "daily_sync.py")], "daily_sync", "定时")
                with sched_lock:
                    sched_runtime["last_daily_ok"] = ok
                    if ok:
                        sched_runtime["last_daily_date"] = today
                        sched_runtime["last_note"] = f"今日日推已完成 ({time.strftime('%H:%M')})"
                    else:
                        sched_runtime["last_note"] = "日推失败，30 分钟后重试"
                persist_sched_state()

            has_rules = any(r.get("enabled", True) for r in (cfg.get("bi_sync") or []))
            if has_rules and (now_ts - last_bi_ts >= bi_interval * 60):
                with sched_lock:
                    sched_runtime["last_bi_ts"] = now_ts
                    sched_runtime["last_note"] = "正在自动双向同步..."
                ok, _ = run_python_job_sync("双向同步", [str(BASE_DIR / "bi_sync.py")], "bi_sync", "定时")
                with sched_lock:
                    sched_runtime["last_bi_ok"] = ok
                    sched_runtime["last_note"] = f"上次自动同步：{'成功' if ok else '有异常'} ({time.strftime('%H:%M')})"
                persist_sched_state()
        except Exception as e:
            with sched_lock:
                sched_runtime["last_note"] = f"调度异常：{e}"
        time.sleep(20)


def build_status() -> dict:
    cfg = load_cfg()
    state = load_json_safe(STATE_PATH, {"playlists": {}, "id_map": {}, "miss_cache": {}})
    rules = cfg.get("bi_sync") or []
    ps = state.get("playlists") or {}
    enabled_cnt = sum(1 for r in rules if r.get("enabled", True))
    total_base = sum(len((ps.get(r.get("name")) or {}).get("base") or []) for r in rules if r.get("enabled", True))
    lx_cfg, ncm_cfg, sc_cfg = cfg.get("lx") or {}, cfg.get("ncm") or {}, cfg.get("scheduler") or {}
    lx_url = str(lx_cfg.get("api_base") or "http://127.0.0.1:9527")
    ncm_url = str(ncm_cfg.get("api_base") or "http://127.0.0.1:3000")
    bi_interval = max(5, int(sc_cfg.get("bi_interval_minutes") or 20))

    with sched_lock:
        sc_rt = dict(sched_runtime)
    next_bi_str = "-"
    if sc_cfg.get("enabled", True) and sc_rt["last_bi_ts"] > 0:
        nxt = sc_rt["last_bi_ts"] + bi_interval * 60
        next_bi_str = time.strftime("%H:%M:%S", time.localtime(nxt)) if nxt > time.time() else "即将执行"

    rows = []
    for r in rules:
        nm = str(r.get("name") or "")
        rows.append({
            "name": nm,
            "enabled": bool(r.get("enabled", True)),
            "lx_target": r.get("lx_target", "userList"),
            "lx_name": r.get("lx_name", nm),
            "ncm_pid": str(r.get("ncm_pid", "")),
            "base_count": len((ps.get(nm) or {}).get("base") or []),
        })

    return {
        "services": {"lxserver": url_reachable(lx_url), "ncm_api": url_reachable(ncm_url)},
        "config_public": {
            "lx_api_base": lx_url,
            "lx_username": str(lx_cfg.get("username") or ""),
            "lx_password_set": bool(lx_cfg.get("password")),
            "daily_playlist_name": str(lx_cfg.get("daily_playlist_name") or "网易云·每日推荐"),
            "ncm_api_base": ncm_url,
            "ncm_cookie_masked": mask_secret(str(ncm_cfg.get("music_u") or "")),
            "scheduler_enabled": bool(sc_cfg.get("enabled", True)),
            "daily_time": str(sc_cfg.get("daily_time") or "07:00"),
            "bi_interval_minutes": bi_interval,
        },
        "scheduler": {
            "last_daily_date": sc_rt["last_daily_date"] or "尚未执行",
            "next_bi_time": next_bi_str,
            "last_note": sc_rt["last_note"],
        },
        "tasks": get_tasks_info(),
        "stats": {
            "rules_total": len(rules),
            "rules_enabled": enabled_cnt,
            "base_songs": total_base,
            "id_map": len(state.get("id_map") or {}),
            "miss_cache": len(state.get("miss_cache") or {}),
        },
        "playlists": rows,
        "job": dict(job_state),
        "now": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def get_wizard_playlists() -> dict:
    cfg = load_cfg()
    ncm_cfg, lx_cfg = cfg.get("ncm") or {}, cfg.get("lx") or {}
    mu = str(ncm_cfg.get("music_u") or "").strip()
    if not mu:
        return {"ok": False, "message": "请先扫码登录或填写网易云 MUSIC_U"}

    ncm = NeteasePlatform(ncm_cfg["api_base"], mu)
    lx = LxServerTarget(lx_cfg["api_base"], lx_cfg["username"], lx_cfg["password"])
    lx.login()

    ncm_pls = ncm.list_user_playlists(limit=200)
    liked_pid = next((p["id"] for p in ncm_pls if p["is_liked"]), "")
    lx_info = lx.list_all_playlists()
    lx_by_name = {p["name"]: p for p in lx_info["user_list"]}

    rule_by_pid = {}
    for r in cfg.get("bi_sync") or []:
        rpid = str(r.get("ncm_pid") or "")
        if rpid == "AUTO_LIKED" and liked_pid:
            rpid = liked_pid
        rule_by_pid[rpid] = r

    items = []
    for p in ncm_pls:
        pid, name = p["id"], p["name"]
        er = rule_by_pid.get(pid)
        if p["is_liked"]:
            lx_target = er.get("lx_target", "loveList") if er else "loveList"
            lx_name = er.get("lx_name", "我喜欢的音乐") if er else "我喜欢的音乐"
            lx_exists, has_source = True, False
            lx_count = lx_info["love_count"] if lx_target == "loveList" else (lx_by_name.get(lx_name) or {}).get("count", 0)
        else:
            lx_target = er.get("lx_target", "userList") if er else "userList"
            lx_name = er.get("lx_name", name) if er else name
            lx_pl = lx_by_name.get(lx_name)
            lx_exists = lx_pl is not None
            lx_count = lx_pl["count"] if lx_pl else 0
            has_source = bool(lx_pl and (lx_pl.get("source") or lx_pl.get("sourceListId")))

        items.append({
            "ncm_pid": pid, "name": name, "ncm_count": p["trackCount"],
            "owned": p["owned"], "is_liked": p["is_liked"],
            "lx_target": lx_target, "lx_name": lx_name,
            "lx_exists": lx_exists, "lx_count": lx_count,
            "has_source_flag": has_source,
            "rule_exists": er is not None,
            "rule_enabled": bool(er.get("enabled", True)) if er else False,
        })
    return {"ok": True, "items": items}


def apply_wizard_selection(selected: list[dict], clear_source: bool = True) -> dict:
    cfg = load_cfg()
    ncm_cfg, lx_cfg = cfg.get("ncm") or {}, cfg.get("lx") or {}
    liked_pid = NeteasePlatform(ncm_cfg["api_base"], ncm_cfg["music_u"]).get_liked_playlist_id()

    lx = LxServerTarget(lx_cfg["api_base"], lx_cfg["username"], lx_cfg["password"], backup_dir=get_backup_dir(cfg))
    lx.login()
    lx_data = lx.get_list_data()
    user_list = lx_data.setdefault("userList", [])
    lx_by_name = {str(p.get("name") or ""): p for p in user_list}

    selected_pids = {str(s["ncm_pid"]) for s in selected}
    rules = cfg.setdefault("bi_sync", [])
    rule_by_pid = {}
    for r in rules:
        rpid = str(r.get("ncm_pid") or "")
        if rpid == "AUTO_LIKED":
            rpid = liked_pid
        rule_by_pid[rpid] = r
        r["enabled"] = rpid in selected_pids

    created_shells = cleared_flags = added_rules = 0
    now_ms = int(time.time() * 1000)
    for idx, s in enumerate(selected):
        pid, name = str(s["ncm_pid"]), str(s["name"])
        is_liked = bool(s.get("is_liked")) or pid == liked_pid
        lx_target = "loveList" if is_liked else str(s.get("lx_target") or "userList")
        lx_name = str(s.get("lx_name") or ("我喜欢的音乐" if is_liked else name))

        if lx_target == "userList":
            if lx_name in lx_by_name:
                pl = lx_by_name[lx_name]
                if clear_source and (pl.get("source") or pl.get("sourceListId")):
                    pl["source"] = None
                    pl["sourceListId"] = None
                    cleared_flags += 1
            else:
                pl = {
                    "id": f"userlist_bisync_{pid}", "name": lx_name,
                    "source": None, "sourceListId": None,
                    "locationUpdateTime": now_ms + idx, "list": [],
                }
                user_list.append(pl)
                lx_by_name[lx_name] = pl
                created_shells += 1

        if pid not in rule_by_pid:
            rules.append({
                "name": "我喜欢的音乐" if is_liked else name,
                "enabled": True, "lx_target": lx_target,
                "lx_name": lx_name, "ncm_pid": "AUTO_LIKED" if is_liked else pid,
            })
            added_rules += 1

    if created_shells or cleared_flags:
        lx._backup(lx_data)
        lx._post_list_data(lx_data)
    save_cfg(cfg)
    return {
        "ok": True,
        "message": f"已保存！启用 {len(selected)} 个歌单（新增规则 {added_rules}，新建壳 {created_shells}，清覆盖标记 {cleared_flags}）",
    }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send_json(self, obj: dict, code: int = 200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict:
        ln = int(self.headers.get("Content-Length") or "0")
        return json.loads(self.rfile.read(ln).decode("utf-8")) if ln > 0 else {}

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/":
            if not INDEX_HTML.exists():
                self._send_json({"ok": False, "message": f"缺少前端文件：{INDEX_HTML}"}, 500)
                return
            raw = INDEX_HTML.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if u.path == "/sources":
            if not SOURCES_HTML.exists():
                return self._send_json({"ok": False, "message": f"缺少前端文件：{SOURCES_HTML}"}, 500)
            raw = SOURCES_HTML.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if u.path == "/api/sources/rank":
            return self._send_json(_source_ranker.get_rank_overview())
        if u.path == "/api/sources":
            return self._send_json(_sources_sync.get_sources_overview())
        if u.path == "/api/status":
            return self._send_json(build_status())
        if u.path == "/api/ncm-check":
            return self._send_json(check_ncm_account())
        if u.path == "/api/log":
            name = (parse_qs(u.query).get("name") or ["bi_sync"])[0]
            return self._send_json({"name": name, "content": read_log_tail(name, 200)})
        if u.path == "/api/ncm/qr/check":
            key = (parse_qs(u.query).get("key") or [""])[0]
            if not key:
                return self._send_json({"ok": False, "code": 800, "message": "缺少 key"})
            try:
                cfg = load_cfg()
                res = NeteasePlatform(cfg["ncm"]["api_base"]).qr_check(key)
                if res.get("code") == 803:
                    mu = res.get("music_u") or ""
                    if not mu:
                        return self._send_json({"ok": False, "code": 803, "message": "未从登录响应提取到 MUSIC_U"})
                    chk = check_ncm_account(mu)
                    if not chk.get("ok"):
                        return self._send_json({"ok": False, "code": 803, "message": f"校验失败：{chk.get('message')}"})
                    cfg.setdefault("ncm", {})["music_u"] = mu
                    save_cfg(cfg)
                    return self._send_json({"ok": True, "code": 803, "nickname": chk.get("nickname")})
                return self._send_json({"ok": True, **res})
            except Exception as e:
                return self._send_json({"ok": False, "code": 500, "message": str(e)})
        if u.path == "/api/wizard/playlists":
            try:
                return self._send_json(get_wizard_playlists())
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)})
        return self._send_json({"ok": False, "message": "Not found"}, 404)

    def do_POST(self):
        if self.headers.get("X-Hub-Action") != "1":
            return self._send_json({"ok": False, "message": "Forbidden"}, 403)
        u = urlparse(self.path)
        if u.path == "/api/sources/toggle":
            try:
                body = self._read_json()
                fn = str(body.get("filename") or "")
                return self._send_json({"ok": True, **_sources_sync.set_source_enabled(fn, bool(body.get("enabled", True)))})
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)}, 400)
        if u.path == "/api/sources/reorder":
            try:
                body = self._read_json()
                return self._send_json({"ok": True, **_sources_sync.reorder_sources(list(body.get("filenames") or []))})
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)}, 400)
        if u.path == "/api/sources/rotate-token":
            return self._send_json({"ok": True, **_sources_sync.rotate_token()})
        if u.path == "/api/sources/mark-synced":
            return self._send_json({"ok": True, **_sources_sync.mark_all_synced()})
        if u.path == "/api/sources/upload":
            try:
                body = self._read_json()
                fn = str(body.get("filename") or "")
                content = str(body.get("content") or "").encode("utf-8")
                return self._send_json({"ok": True, **_sources_sync.save_uploaded_source(fn, content)})
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)}, 400)
        if u.path == "/api/sources/rank/start":
            body = self._read_json()
            ok, msg = _source_ranker.start_benchmark_bg(
                sample_size=int(body.get("samples") or 8),
                quality=str(body.get("quality") or "flac"),
                verify_audio=bool(body.get("verify_audio", True)),
                auto_apply=bool(body.get("auto_apply", False)),
            )
            return self._send_json({"ok": ok, "message": msg})
        if u.path == "/api/sources/rank/apply":
            try:
                body = self._read_json()
                q = str(body.get("quality") or "") or None
                return self._send_json(_source_ranker.apply_ranking(quality=q))
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)}, 400)
        if u.path == "/api/sources/rank/auto-config":
            try:
                body = self._read_json()
                res = _source_ranker.update_auto_config(
                    enabled=bool(body.get("enabled", True)),
                    interval_days=int(body.get("interval_days") or 7),
                    quality=str(body.get("quality") or "flac"),
                    samples=int(body.get("samples") or 8),
                    verify_audio=bool(body.get("verify_audio", True)),
                    auto_apply=bool(body.get("auto_apply", True)),
                )
                return self._send_json({"ok": True, **res})
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)}, 400)
        if u.path == "/api/sources/delete":
            try:
                body = self._read_json()
                return self._send_json({"ok": True, **_sources_sync.delete_source(str(body.get("filename") or ""))})
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)}, 400)
        if u.path == "/api/action/daily":
            ok, msg = start_python_job_bg("拉取每日推荐", [str(BASE_DIR / "daily_sync.py")], "daily_sync")
            return self._send_json({"ok": ok, "message": msg})
        if u.path == "/api/action/bi":
            ok, msg = start_python_job_bg("双向同步全部歌单", [str(BASE_DIR / "bi_sync.py")], "bi_sync")
            return self._send_json({"ok": ok, "message": msg})
        if u.path == "/api/action/bi-dry":
            ok, msg = start_python_job_bg("干跑预览双向同步", [str(BASE_DIR / "bi_sync.py"), "--dry-run"], None)
            return self._send_json({"ok": ok, "message": msg})
        if u.path == "/api/action/clear-miss":
            st = load_json_safe(STATE_PATH, {"playlists": {}, "id_map": {}, "miss_cache": {}})
            cnt = len(st.get("miss_cache") or {})
            st["miss_cache"] = {}
            atomic_write_json(STATE_PATH, st)
            return self._send_json({"ok": True, "message": f"已清空 {cnt} 条未匹配缓存"})
        if u.path == "/api/playlist/toggle":
            body = self._read_json()
            name, enabled = str(body.get("name") or ""), bool(body.get("enabled", True))
            cfg = load_cfg()
            for r in cfg.get("bi_sync") or []:
                if str(r.get("name")) == name:
                    r["enabled"] = enabled
                    save_cfg(cfg)
                    return self._send_json({"ok": True})
            return self._send_json({"ok": False, "message": "未找到该规则"}, 404)
        if u.path == "/api/config/cookie":
            mu = clean_music_u(str(self._read_json().get("music_u") or ""))
            if not mu:
                return self._send_json({"ok": False, "message": "MUSIC_U 为空"})
            chk = check_ncm_account(mu)
            if not chk.get("ok"):
                return self._send_json({"ok": False, "message": f"验证失败：{chk.get('message')}"})
            cfg = load_cfg()
            cfg.setdefault("ncm", {})["music_u"] = mu
            save_cfg(cfg)
            return self._send_json({"ok": True, "nickname": chk.get("nickname")})
        if u.path == "/api/ncm/qr/start":
            try:
                data = NeteasePlatform(load_cfg()["ncm"]["api_base"]).qr_start()
                return self._send_json({"ok": True, **data})
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)})
        if u.path == "/api/wizard/apply":
            try:
                body = self._read_json()
                return self._send_json(apply_wizard_selection(body.get("selected") or [], bool(body.get("clear_source", True))))
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)})
        if u.path == "/api/lx/test":
            try:
                body, cfg = self._read_json(), load_cfg()
                url = str(body.get("api_base") or cfg["lx"]["api_base"])
                user = str(body.get("username") or cfg["lx"]["username"])
                pwd = str(body.get("password") or "") or str(cfg["lx"].get("password") or "")
                LxServerTarget(url, user, pwd).login()
                warn = "（提示：密码含非英文字符，建议改为纯英文/数字）" if not pwd.isascii() else ""
                return self._send_json({"ok": True, "message": f"LXServer 登录成功！{warn}"})
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)})
        if u.path == "/api/config/connections":
            try:
                body, cfg = self._read_json(), load_cfg()
                cfg.setdefault("lx", {})
                cfg.setdefault("ncm", {})
                cfg.setdefault("scheduler", {})
                if body.get("lx_api_base"):
                    cfg["lx"]["api_base"] = str(body["lx_api_base"]).rstrip("/")
                if body.get("lx_username"):
                    cfg["lx"]["username"] = str(body["lx_username"])
                if body.get("lx_password"):
                    cfg["lx"]["password"] = str(body["lx_password"])
                if body.get("daily_playlist_name"):
                    cfg["lx"]["daily_playlist_name"] = str(body["daily_playlist_name"])
                if body.get("ncm_api_base"):
                    cfg["ncm"]["api_base"] = str(body["ncm_api_base"]).rstrip("/")
                cfg["scheduler"]["enabled"] = bool(body.get("scheduler_enabled", True))
                if body.get("daily_time"):
                    cfg["scheduler"]["daily_time"] = str(body["daily_time"])
                cfg["scheduler"]["bi_interval_minutes"] = max(5, int(body.get("bi_interval_minutes") or 20))
                save_cfg(cfg)
                return self._send_json({"ok": True})
            except Exception as e:
                return self._send_json({"ok": False, "message": str(e)})
        return self._send_json({"ok": False, "message": "Not found"}, 404)


import sources_sync as _sources_sync
import source_ranker as _source_ranker
SOURCES_HTML = BASE_DIR / "web" / "sources.html"


def main():
    load_cfg(create_if_missing=True)
    load_sched_state()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    _d_ok, _d_msg = _sources_sync.start_dist_server_bg()
    _r_ok, _r_msg = _source_ranker.start_auto_rank_scheduler_bg()
    print(f"Source Ranker: {_r_msg}")
    print(f"Sources Dist: {_d_msg}")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"MusicHub Dashboard running at http://{HOST}:{PORT}/")
    server.serve_forever()


if __name__ == "__main__":
    main()