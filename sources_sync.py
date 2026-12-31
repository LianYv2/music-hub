from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import socket
import threading
import zlib
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from common import BASE_DIR, atomic_write_json, load_cfg, load_json_safe

SOURCES_STATE_PATH = BASE_DIR / "sources_state.json"
_STATE_LOCK = threading.RLock()
_DIST_SERVER: ThreadingHTTPServer | None = None
_DIST_THREAD: threading.Thread | None = None

_META_RE = re.compile(
    r"^\s*\*?\s*@(name|description|version|author|homepage)\s+(.+?)\s*$",
    re.MULTILINE,
)
_DOCBLOCK_RE = re.compile(r"/\*[\s\S]*?\*/")


def _default_state() -> dict:
    return {
        "token": "",
        "order": [],
        "disabled": [],
        "synced_hashes": {},
        "updated_at": "",
    }


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def get_sources_cfg(cfg: dict | None = None) -> dict:
    raw = ((cfg if cfg is not None else load_cfg()).get("sources") or {})
    return {
        "enabled": bool(raw.get("enabled", True)),
        "relay_source_path": os.environ.get(
            "MUSIC_HUB_RELAY_PATH", raw.get("relay_source_path", "../lx-relay-source.js")
        ),
        "sources_dir": os.environ.get(
            "MUSIC_HUB_SOURCES_DIR", raw.get("sources_dir", "../exported-sources")
        ),
        "dist_host": str(raw.get("dist_host", "0.0.0.0")),
        "dist_port": int(raw.get("dist_port", 9529)),
        "public_base_url": str(raw.get("public_base_url", "")).rstrip("/"),
    }


def _resolve_path(raw: str) -> Path:
    p = Path(raw)
    return p if p.is_absolute() else (BASE_DIR / p).resolve()


def _load_state() -> dict:
    state = load_json_safe(SOURCES_STATE_PATH, _default_state())
    dirty = False
    if not state.get("token"):
        state["token"] = secrets.token_urlsafe(18)
        dirty = True
    for k, v in _default_state().items():
        if k not in state:
            state[k] = v
            dirty = True
    if dirty:
        atomic_write_json(SOURCES_STATE_PATH, state)
    return state


def _save_state(state: dict):
    state["updated_at"] = _now_str()
    atomic_write_json(SOURCES_STATE_PATH, state)


def decompress_lx_script(script: str) -> str:
    s = script or ""
    if not s.startswith("gz_"):
        return s
    raw = base64.b64decode(s[3:])
    return zlib.decompress(raw).decode("utf-8", errors="replace")


def compress_lx_script(text: str) -> str:
    data = zlib.compress(text.encode("utf-8"))
    return "gz_" + base64.b64encode(data).decode("ascii")


def parse_lx_script_meta(text: str, fallback_name: str) -> dict:
    meta = {
        "name": fallback_name,
        "description": "",
        "version": "",
        "author": "",
        "homepage": "",
    }
    block = _DOCBLOCK_RE.search(text[:4096])
    target = block.group(0) if block else text[:2048]
    for m in _META_RE.finditer(target):
        key, val = m.group(1), m.group(2).strip()
        if val:
            meta[key] = val
    return meta


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def detect_lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def get_public_base_url(cfg: dict | None = None) -> str:
    scfg = get_sources_cfg(cfg)
    if scfg["public_base_url"]:
        return scfg["public_base_url"]
    return f"http://{detect_lan_ip()}:{scfg['dist_port']}"


def _inspect_file(path: Path, is_relay: bool, slug: str, disabled_set: set[str], synced_hashes: dict) -> dict:
    data = path.read_bytes()
    text = data.decode("utf-8-sig", errors="replace")
    digest = sha256_bytes(data)
    short_hash = digest[:8]
    meta = parse_lx_script_meta(text, path.stem)
    key = "__RELAY__" if is_relay else path.name
    prev_hash = synced_hashes.get(key)
    is_updated = (prev_hash is not None and prev_hash != digest) or (prev_hash is None and len(synced_hashes) > 0)
    return {
        "key": key,
        "filename": path.name,
        "slug": slug,
        "is_relay": is_relay,
        "enabled": True if is_relay else (path.name not in disabled_set),
        "locked": is_relay,
        "size": len(data),
        "sha256": digest,
        "short_hash": short_hash,
        "mtime": datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
        "is_updated": is_updated,
        "duplicate_of": [],
        "meta": meta,
        "_path": path,
    }


def scan_sources(cfg: dict | None = None, include_paths: bool = False) -> tuple[dict, list[dict]]:
    scfg = get_sources_cfg(cfg)
    relay_path = _resolve_path(scfg["relay_source_path"])
    sources_dir = _resolve_path(scfg["sources_dir"])

    with _STATE_LOCK:
        state = _load_state()
        order: list[str] = list(state.get("order") or [])
        disabled_set = set(state.get("disabled") or [])
        synced_hashes: dict = dict(state.get("synced_hashes") or {})

        items: list[dict] = []
        if relay_path.is_file():
            items.append(_inspect_file(relay_path, True, "relay.js", disabled_set, synced_hashes))

        if sources_dir.is_dir():
            relay_resolved = relay_path.resolve() if relay_path.exists() else None
            found: dict[str, Path] = {}
            for p in sources_dir.iterdir():
                if not p.is_file() or p.suffix.lower() != ".js":
                    continue
                if relay_resolved and p.resolve() == relay_resolved:
                    continue
                found[p.name] = p

            ordered_names = [n for n in order if n in found]
            new_names = sorted(n for n in found if n not in ordered_names)
            final_names = ordered_names + new_names

            if final_names != order:
                state["order"] = final_names
                _save_state(state)

            for idx, name in enumerate(final_names, start=1):
                p = found[name]
                raw_hash8 = sha256_bytes(p.read_bytes())[:8]
                slug = f"s{idx:02d}_{raw_hash8}.js"
                items.append(_inspect_file(p, False, slug, disabled_set, synced_hashes))

        hash_owners: dict[str, list[str]] = {}
        for it in items:
            if it["is_relay"]:
                continue
            hash_owners.setdefault(it["sha256"], []).append(it["filename"])
        for it in items:
            if it["is_relay"]:
                continue
            owners = hash_owners.get(it["sha256"], [])
            if len(owners) > 1:
                it["duplicate_of"] = [n for n in owners if n != it["filename"]]

        if not include_paths:
            for it in items:
                it.pop("_path", None)
        return state, items


def list_sources_for_lxserver(cfg: dict | None = None) -> list[dict]:
    """Return ONLY enabled standalone sources for lxserver. NEVER includes relay."""
    _, items = scan_sources(cfg, include_paths=True)
    return [it for it in items if not it["is_relay"] and it["enabled"]]


def get_sources_overview(cfg: dict | None = None) -> dict:
    scfg = get_sources_cfg(cfg)
    state, items = scan_sources(cfg, include_paths=False)
    base_url = get_public_base_url(cfg)
    token = state["token"]
    for it in items:
        it["raw_url"] = f"{base_url}/raw/{it['slug']}?token={token}"
    return {
        "enabled": scfg["enabled"],
        "dist_running": bool(_DIST_SERVER is not None and _DIST_THREAD is not None and _DIST_THREAD.is_alive()),
        "dist_port": scfg["dist_port"],
        "dist_page_url": f"{base_url}/?token={token}",
        "bundle_url": f"{base_url}/export/user_api.json?token={token}",
        "token": token,
        "relay_exists": any(it["is_relay"] for it in items),
        "total_count": len(items),
        "enabled_count": sum(1 for it in items if it["enabled"]),
        "updated_count": sum(1 for it in items if it["is_updated"]),
        "duplicate_count": sum(1 for it in items if it["duplicate_of"]),
        "updated_at": state.get("updated_at", ""),
        "items": items,
    }


def set_source_enabled(filename: str, enabled: bool) -> dict:
    with _STATE_LOCK:
        state = _load_state()
        disabled = set(state.get("disabled") or [])
        if enabled:
            disabled.discard(filename)
        else:
            disabled.add(filename)
        state["disabled"] = sorted(disabled)
        _save_state(state)
    return get_sources_overview()


def reorder_sources(filenames: list[str]) -> dict:
    with _STATE_LOCK:
        state = _load_state()
        current = list(state.get("order") or [])
        seen: set[str] = set()
        new_order: list[str] = []
        for name in filenames:
            if name in current and name not in seen:
                new_order.append(name)
                seen.add(name)
        for name in current:
            if name not in seen:
                new_order.append(name)
        state["order"] = new_order
        _save_state(state)
    return get_sources_overview()


def rotate_token() -> dict:
    with _STATE_LOCK:
        state = _load_state()
        state["token"] = secrets.token_urlsafe(18)
        _save_state(state)
    return get_sources_overview()


def mark_all_synced(cfg: dict | None = None) -> dict:
    _, items = scan_sources(cfg, include_paths=False)
    with _STATE_LOCK:
        state = _load_state()
        state["synced_hashes"] = {it["key"]: it["sha256"] for it in items}
        _save_state(state)
    return get_sources_overview(cfg)


def save_uploaded_source(filename: str, content: bytes, cfg: dict | None = None) -> dict:
    scfg = get_sources_cfg(cfg)
    sources_dir = _resolve_path(scfg["sources_dir"])
    relay_path = _resolve_path(scfg["relay_source_path"])
    sources_dir.mkdir(parents=True, exist_ok=True)

    safe_name = Path(filename or "").name.strip()
    if not safe_name or safe_name in (".", "..") or not safe_name.lower().endswith(".js"):
        raise ValueError("Only .js files are allowed")
    target = (sources_dir / safe_name).resolve()
    if target.parent != sources_dir.resolve():
        raise ValueError("Invalid filename")
    if relay_path.exists() and target == relay_path.resolve():
        raise ValueError("Refusing to overwrite relay source")
    if not content:
        raise ValueError("Empty script content")
    content.decode("utf-8-sig")
    tmp = target.with_suffix(".js.tmp")
    tmp.write_bytes(content)
    os.replace(tmp, target)
    return get_sources_overview(cfg)


def delete_source(filename: str, cfg: dict | None = None) -> dict:
    scfg = get_sources_cfg(cfg)
    sources_dir = _resolve_path(scfg["sources_dir"])
    relay_path = _resolve_path(scfg["relay_source_path"])
    safe_name = Path(filename or "").name.strip()
    if not safe_name or not safe_name.lower().endswith(".js"):
        raise ValueError("Invalid filename")
    target = (sources_dir / safe_name).resolve()
    if target.parent != sources_dir.resolve():
        raise ValueError("Invalid filename")
    if relay_path.exists() and target == relay_path.resolve():
        raise ValueError("Refusing to delete relay source")
    if not target.is_file():
        raise FileNotFoundError(safe_name)
    target.unlink()
    with _STATE_LOCK:
        state = _load_state()
        state["order"] = [n for n in state.get("order", []) if n != safe_name]
        state["disabled"] = [n for n in state.get("disabled", []) if n != safe_name]
        state.get("synced_hashes", {}).pop(safe_name, None)
        _save_state(state)
    return get_sources_overview(cfg)


def export_user_api_json(
    cfg: dict | None = None,
    include_relay: bool = True,
    only_enabled: bool = True,
    compress: bool = True,
) -> bytes:
    _, items = scan_sources(cfg, include_paths=True)
    user_apis = []
    for it in items:
        if it["is_relay"] and not include_relay:
            continue
        if only_enabled and not it["enabled"]:
            continue
        raw_text = it["_path"].read_bytes().decode("utf-8-sig", errors="replace")
        meta = it["meta"]
        user_apis.append(
            {
                "id": f"musichub_{'relay' if it['is_relay'] else it['short_hash']}",
                "name": meta["name"],
                "description": meta["description"],
                "version": meta["version"],
                "author": meta["author"],
                "homepage": meta["homepage"],
                "allowShowUpdateAlert": not it["is_relay"],
                "script": compress_lx_script(raw_text) if compress else raw_text,
            }
        )
    payload = {"userApis": user_apis}
    return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")


def _render_mobile_html(cfg: dict, token: str) -> bytes:
    _, items = scan_sources(cfg, include_paths=False)
    base_url = get_public_base_url(cfg)
    enabled_items = [it for it in items if it["enabled"]]

    cards_html: list[str] = []
    for idx, it in enumerate(enabled_items, start=1):
        meta = it["meta"]
        raw_url = f"{base_url}/raw/{it['slug']}?token={token}"
        badges: list[str] = []
        if it["is_relay"]:
            badges.append('<span class="badge relay">置顶 · 在家推荐</span>')
        if meta["version"]:
            badges.append(f'<span class="badge ver">{html.escape(meta["version"])}</span>')
        if it["is_updated"]:
            badges.append('<span class="badge upd">已更新</span>')
        if it["duplicate_of"]:
            badges.append('<span class="badge dup">重复内容</span>')
        desc = html.escape(meta["description"] or it["filename"])
        name = html.escape(meta["name"])
        url_esc = html.escape(raw_url, quote=True)
        cls = "card relay-card" if it["is_relay"] else "card"
        cards_html.append(
            f"""
            <div class="{cls}">
              <div class="card-head">
                <div class="title"><span class="idx">#{idx}</span> {name}</div>
                <div class="badges">{''.join(badges)}</div>
              </div>
              <div class="desc">{desc}</div>
              <div class="meta">哈希 {it['short_hash']} · 更新 {html.escape(it['mtime'])} · {it['size']} B</div>
              <div class="actions">
                <button class="btn primary" data-copy="{url_esc}" onclick="copyUrl(this)">复制导入链接</button>
                <a class="btn" href="{url_esc}" download="{html.escape(it['slug'], quote=True)}">下载 .js</a>
              </div>
            </div>"""
        )

    bundle_url = html.escape(f"{base_url}/export/user_api.json?token={token}", quote=True)
    page = f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>MusicHub 音源分发</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 14px; font-family: -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; background: #0f172a; color: #e2e8f0; }}
  .wrap {{ max-width: 720px; margin: 0 auto; }}
  h1 {{ font-size: 20px; margin: 4px 0 6px; }}
  .sub {{ font-size: 13px; color: #94a3b8; line-height: 1.5; margin-bottom: 14px; }}
  .tip {{ background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 10px 12px; font-size: 13px; color: #cbd5e1; margin-bottom: 14px; line-height: 1.6; }}
  .toolbar {{ display: flex; gap: 8px; margin-bottom: 14px; flex-wrap: wrap; }}
  .card {{ background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 12px; margin-bottom: 10px; }}
  .relay-card {{ border-color: #38bdf8; background: linear-gradient(135deg,#0f2942,#1e293b); }}
  .card-head {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; flex-wrap: wrap; }}
  .title {{ font-size: 16px; font-weight: 600; word-break: break-all; }}
  .idx {{ color: #38bdf8; margin-right: 4px; }}
  .badges {{ display: flex; gap: 4px; flex-wrap: wrap; }}
  .badge {{ font-size: 11px; padding: 2px 7px; border-radius: 999px; background: #334155; color: #e2e8f0; }}
  .badge.relay {{ background: #0284c7; color: #fff; }}
  .badge.upd {{ background: #d97706; color: #fff; }}
  .badge.dup {{ background: #b91c1c; color: #fff; }}
  .badge.ver {{ background: #334155; color: #93c5fd; }}
  .desc {{ font-size: 13px; color: #cbd5e1; margin: 6px 0 4px; word-break: break-word; }}
  .meta {{ font-size: 12px; color: #64748b; margin-bottom: 10px; }}
  .actions {{ display: flex; gap: 8px; }}
  .btn {{ display: inline-flex; align-items: center; justify-content: center; flex: 1; padding: 9px 12px; border-radius: 8px; border: 1px solid #475569; background: #0f172a; color: #e2e8f0; text-decoration: none; font-size: 14px; cursor: pointer; }}
  .btn.primary {{ background: #2563eb; border-color: #2563eb; color: #fff; font-weight: 600; }}
  .toast {{ position: fixed; left: 50%; bottom: 20px; transform: translateX(-50%); background: #10b981; color: #052e16; padding: 8px 16px; border-radius: 999px; font-weight: 600; font-size: 13px; opacity: 0; transition: opacity .2s; pointer-events: none; }}
  .toast.show {{ opacity: 1; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>MusicHub 音源分发（只读）</h1>
  <div class="sub">共 {len(enabled_items)} 个启用源 · 在家连 Wi-Fi 优先用 #1，出门断网切到下方独立源。</div>
  <div class="tip">
    <b>手机/平板导入方法：</b>洛雪音乐 → 设置 → 自定义源 → 自定义源管理 → <b>在线导入</b> → 粘贴刚才复制的链接。导入后脚本会保存在本地，出门断网也能直接用。
  </div>
  <div class="toolbar">
    <a class="btn" href="{bundle_url}" download="user_api.json">下载合并版 user_api.json</a>
  </div>
  {''.join(cards_html)}
</div>
<div id="toast" class="toast">已复制链接</div>
<script>
function showToast(msg) {{
  var t = document.getElementById('toast');
  t.textContent = msg;
  t.classList.add('show');
  setTimeout(function() {{ t.classList.remove('show'); }}, 1600);
}}
function fallbackCopy(text) {{
  var ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.left = '-9999px';
  document.body.appendChild(ta);
  ta.focus();
  ta.select();
  try {{
    var ok = document.execCommand('copy');
    showToast(ok ? '已复制链接' : '复制失败，请长按下载');
  }} catch (e) {{
    showToast('复制失败，请手动复制');
  }}
  document.body.removeChild(ta);
}}
function copyUrl(btn) {{
  var text = btn.getAttribute('data-copy');
  if (navigator.clipboard && window.isSecureContext) {{
    navigator.clipboard.writeText(text).then(
      function() {{ showToast('已复制链接'); }},
      function() {{ fallbackCopy(text); }}
    );
  }} else {{
    fallbackCopy(text);
  }}
}}
</script>
</body>
</html>"""
    return page.encode("utf-8")


class DistHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _check_token(self, qs: dict) -> tuple[bool, str]:
        provided = (qs.get("token") or [""])[0]
        with _STATE_LOCK:
            expected = _load_state()["token"]
        ok = bool(provided) and hmac.compare_digest(provided, expected)
        return ok, expected

    def _send_bytes(self, data: bytes, content_type: str, code: int = 200, extra_headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        ok, token = self._check_token(qs)
        if not ok:
            self._send_bytes(b"Forbidden: invalid token", "text/plain; charset=utf-8", 403)
            return

        cfg = load_cfg()
        path = parsed.path

        if path == "/":
            body = _render_mobile_html(cfg, token)
            self._send_bytes(body, "text/html; charset=utf-8")
            return

        if path == "/api/manifest.json":
            _, items = scan_sources(cfg, include_paths=False)
            base_url = get_public_base_url(cfg)
            data = [
                {
                    "slug": it["slug"],
                    "name": it["meta"]["name"],
                    "version": it["meta"]["version"],
                    "is_relay": it["is_relay"],
                    "short_hash": it["short_hash"],
                    "is_updated": it["is_updated"],
                    "url": f"{base_url}/raw/{it['slug']}?token={token}",
                }
                for it in items
                if it["enabled"]
            ]
            self._send_bytes(json.dumps({"items": data}, ensure_ascii=False, indent=2).encode("utf-8"), "application/json; charset=utf-8")
            return

        if path == "/export/user_api.json":
            body = export_user_api_json(cfg, include_relay=True, only_enabled=True, compress=True)
            self._send_bytes(
                body,
                "application/json; charset=utf-8",
                extra_headers={"Content-Disposition": 'attachment; filename="user_api.json"'},
            )
            return

        if path.startswith("/raw/") and path.endswith(".js"):
            slug = path[len("/raw/"):]
            _, items = scan_sources(cfg, include_paths=True)
            target = next((it for it in items if it["slug"] == slug and it["enabled"]), None)
            if not target:
                self._send_bytes(b"Not found", "text/plain; charset=utf-8", 404)
                return
            data = target["_path"].read_bytes()
            self._send_bytes(
                data,
                "application/javascript; charset=utf-8",
                extra_headers={"Content-Disposition": f'attachment; filename="{slug}"'},
            )
            return

        self._send_bytes(b"Not found", "text/plain; charset=utf-8", 404)

    def do_POST(self):
        self._send_bytes(b"Method Not Allowed", "text/plain; charset=utf-8", 405)


def start_dist_server_bg(cfg: dict | None = None) -> tuple[bool, str]:
    global _DIST_SERVER, _DIST_THREAD
    scfg = get_sources_cfg(cfg)
    if not scfg["enabled"]:
        return False, "sources dist disabled"
    if _DIST_SERVER is not None and _DIST_THREAD is not None and _DIST_THREAD.is_alive():
        return True, "already running"
    try:
        server = ThreadingHTTPServer((scfg["dist_host"], scfg["dist_port"]), DistHandler)
    except OSError as e:
        return False, f"bind failed on {scfg['dist_host']}:{scfg['dist_port']}: {e}"
    t = threading.Thread(target=server.serve_forever, daemon=True, name="SourcesDistServer")
    t.start()
    _DIST_SERVER = server
    _DIST_THREAD = t
    return True, f"listening on {scfg['dist_host']}:{scfg['dist_port']}"


if __name__ == "__main__":
    import sys

    if "--serve" in sys.argv:
        ok, msg = start_dist_server_bg()
        ov = get_sources_overview()
        print(msg)
        if ok:
            print("LAN URL:", ov["dist_page_url"])
            try:
                threading.Event().wait()
            except KeyboardInterrupt:
                pass
    else:
        print(json.dumps(get_sources_overview(), ensure_ascii=False, indent=2))