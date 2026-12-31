from __future__ import annotations

import argparse
import json
import random
import re
import statistics
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from common import BASE_DIR, atomic_write_json, load_cfg, load_json_safe
import sources_sync

SCORES_PATH = BASE_DIR / "source_scores.json"
_RANK_LOCK = threading.RLock()
_AUTO_THREAD: threading.Thread | None = None

_RANK_STATUS: dict[str, Any] = {
    "running": False,
    "quality": "",
    "progress": 0,
    "total": 0,
    "current": "",
    "message": "",
    "last_error": "",
    "started_at": "",
    "finished_at": "",
}

PLATFORMS = ("wy", "tx", "kg", "kw", "mg")
QUALITY_RANK = {"128k": 1, "320k": 2, "flac": 3, "flac24bit": 4}
DEFAULT_AUTO_RANK = {
    "enabled": True,
    "interval_days": 7,
    "quality": "flac",
    "samples": 8,
    "verify_audio": True,
    "auto_apply": True,
}

_PREFIX_RE = re.compile(r"^\d+[_.\-\s]+")
_NORM_RE = re.compile(r"[\s_\-\[\]\(\)（）\.]+")


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _load_store() -> dict:
    raw = load_json_safe(SCORES_PATH, {})
    dirty = False
    store: dict[str, Any] = dict(raw) if isinstance(raw, dict) else {}

    if "reports" not in store or not isinstance(store["reports"], dict):
        store["reports"] = {}
        # 兼容迁移旧版单榜结构
        if isinstance(raw, dict) and raw.get("results"):
            old_q = str(raw.get("quality_target") or "320k")
            legacy = {k: v for k, v in raw.items() if k not in ("reports", "auto_rank", "last_auto_run_ts")}
            store["reports"][old_q] = legacy
            store["active_quality"] = old_q
        dirty = True

    if "auto_rank" not in store or not isinstance(store["auto_rank"], dict):
        store["auto_rank"] = dict(DEFAULT_AUTO_RANK)
        dirty = True
    else:
        for k, v in DEFAULT_AUTO_RANK.items():
            if k not in store["auto_rank"]:
                store["auto_rank"][k] = v
                dirty = True

    if "last_auto_run_ts" not in store:
        store["last_auto_run_ts"] = time.time()
        dirty = True

    if "active_quality" not in store:
        store["active_quality"] = "flac" if "flac" in store["reports"] else next(iter(store["reports"]), "flac")
        dirty = True

    if dirty:
        atomic_write_json(SCORES_PATH, store)
    return store


def _save_store(store: dict):
    atomic_write_json(SCORES_PATH, store)


def _http_json(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    payload: dict | None = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    hdrs = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace") if e.fp else ""
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except Exception:
            parsed = {"raw": raw[:300]}
        return e.code, parsed


def _lx_login(api_base: str, username: str, password: str) -> str:
    code, data = _http_json(
        "POST",
        f"{api_base}/api/user/login",
        payload={"username": username, "password": password},
        timeout=10.0,
    )
    if code != 200 or not data.get("token"):
        raise RuntimeError(f"lxserver login failed (HTTP {code}): {data}")
    return str(data["token"])


def _parse_flac_streaminfo(chunk: bytes) -> tuple[int, int]:
    """Return (sample_rate, bits_per_sample) if chunk begins with FLAC STREAMINFO."""
    if len(chunk) >= 22 and chunk[:4] == b"fLaC" and (chunk[4] & 0x7F) == 0:
        sr = (chunk[18] << 12) | (chunk[19] << 4) | ((chunk[20] & 0xF0) >> 4)
        bps = (((chunk[20] & 0x01) << 4) | ((chunk[21] & 0xF0) >> 4)) + 1
        return sr, bps
    return 0, 0


def _check_audio_url(url: str, timeout: float = 4.0) -> dict[str, Any]:
    if not url or not url.startswith(("http://", "https://")):
        return {"ok": False, "reason": "invalid_url", "is_lossless": False, "bps": 0, "sample_rate": 0, "total_mb": 0.0}

    url_path = urllib.parse.urlparse(url).path.lower()
    req = urllib.request.Request(
        url,
        headers={
            "Range": "bytes=0-1023",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            clen = resp.headers.get("Content-Length")
            crange = resp.headers.get("Content-Range") or ""
            chunk = resp.read(256)
            if resp.status not in (200, 206):
                return {"ok": False, "reason": f"http_{resp.status}", "is_lossless": False, "bps": 0, "sample_rate": 0, "total_mb": 0.0}
            if "text/html" in ctype or "application/json" in ctype:
                return {"ok": False, "reason": f"bad_ctype:{ctype.split(';')[0]}", "is_lossless": False, "bps": 0, "sample_rate": 0, "total_mb": 0.0}

            total_bytes = 0
            if "/" in crange:
                tail = crange.rsplit("/", 1)[1].strip()
                if tail.isdigit():
                    total_bytes = int(tail)
            elif clen and str(clen).isdigit():
                total_bytes = int(clen)

            if len(chunk) < 32 and (0 < total_bytes < 1024):
                return {"ok": False, "reason": "tiny_body", "is_lossless": False, "bps": 0, "sample_rate": 0, "total_mb": 0.0}

            sr, bps = _parse_flac_streaminfo(chunk)
            is_wav = len(chunk) >= 12 and chunk[:4] == b"RIFF" and chunk[8:12] == b"WAVE"
            is_ape = chunk[:3] == b"MAC"
            is_lossless = (
                bps > 0
                or is_wav
                or is_ape
                or any(k in ctype for k in ("flac", "wav", "ape"))
                or url_path.endswith((".flac", ".wav", ".ape"))
            )
            return {
                "ok": True,
                "reason": f"ok:{resp.status}",
                "is_lossless": is_lossless,
                "bps": bps,
                "sample_rate": sr,
                "total_mb": round(total_bytes / (1024 * 1024), 1) if total_bytes > 0 else 0.0,
            }
    except urllib.error.HTTPError as e:
        return {"ok": False, "reason": f"http_{e.code}", "is_lossless": False, "bps": 0, "sample_rate": 0, "total_mb": 0.0}
    except Exception as e:
        return {"ok": False, "reason": f"err:{type(e).__name__}", "is_lossless": False, "bps": 0, "sample_rate": 0, "total_mb": 0.0}


def _build_song_info(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    source = str(raw.get("source") or meta.get("source") or "").strip()
    if source not in PLATFORMS:
        return None
    raw_id = str(raw.get("songmid") or meta.get("songId") or raw.get("id") or "")
    song_id = re.sub(r"^[^_]+_", "", raw_id).strip()
    if not song_id:
        return None
    info: dict[str, Any] = {
        "id": f"{source}_{song_id}",
        "songmid": song_id,
        "source": source,
        "name": str(raw.get("name") or ""),
        "singer": str(raw.get("singer") or ""),
        "albumName": str(raw.get("albumName") or meta.get("albumName") or ""),
        "interval": raw.get("interval"),
        "meta": {
            "songId": song_id,
            "albumName": str(raw.get("albumName") or meta.get("albumName") or ""),
        },
    }
    for k in ("hash", "strMediaMid", "copyrightId"):
        val = raw.get(k) or meta.get(k)
        if val:
            info[k] = val
            info["meta"][k] = val
    return info


def _fetch_habit_pool(api_base: str, headers: dict[str, str]) -> tuple[dict[str, float], list[dict]]:
    code, data = _http_json("GET", f"{api_base}/api/user/list", headers=headers, timeout=15.0)
    if code != 200:
        raise RuntimeError(f"GET /api/user/list failed (HTTP {code})")
    payload = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data

    weighted_counts: Counter[str] = Counter()
    pool_love: list[dict] = []
    pool_other: list[dict] = []
    seen_ids: set[str] = set()

    def _add_tracks(tracks: Any, weight: int, is_love: bool):
        if not isinstance(tracks, list):
            return
        for tr in tracks:
            si = _build_song_info(tr)
            if not si:
                continue
            weighted_counts[si["source"]] += weight
            if si["id"] in seen_ids:
                continue
            seen_ids.add(si["id"])
            (pool_love if is_love else pool_other).append(si)

    if isinstance(payload, dict):
        if "loveList" in payload:
            _add_tracks(payload.get("loveList"), weight=3, is_love=True)
        if "defaultList" in payload:
            _add_tracks(payload.get("defaultList"), weight=1, is_love=False)
        for pl in payload.get("userList") or []:
            if isinstance(pl, dict):
                _add_tracks(pl.get("list") or pl.get("musicList") or [], weight=1, is_love=False)
        if not seen_ids:
            for k, v in payload.items():
                if isinstance(v, list):
                    _add_tracks(v, weight=(3 if "love" in k.lower() else 1), is_love=("love" in k.lower()))
    elif isinstance(payload, list):
        for pl in payload:
            if isinstance(pl, dict):
                is_love = str(pl.get("id") or "") == "loveList"
                _add_tracks(pl.get("list") or pl.get("musicList") or [], weight=(3 if is_love else 1), is_love=is_love)

    total_w = sum(weighted_counts.values())
    if total_w <= 0:
        raise RuntimeError("No supported tracks found in lxserver playlists")
    weights = {p: round(weighted_counts[p] / total_w, 4) for p in PLATFORMS if weighted_counts[p] > 0}
    return weights, (pool_love + pool_other)


GUARANTEED_PLATFORMS = ("wy", "tx", "kw", "kg", "mg")


def _pick_samples(weights: dict[str, float], pool: list[dict], sample_size: int) -> list[dict]:
    by_plat: dict[str, list[dict]] = {}
    for tr in pool:
        by_plat.setdefault(tr["source"], []).append(tr)
    rng = random.Random()
    for items in by_plat.values():
        rng.shuffle(items)

    quotas: dict[str, int] = {}
    remaining = sample_size
    sorted_plats = sorted(weights.items(), key=lambda kv: kv[1], reverse=True)
    dominant_plat = sorted_plats[0][0] if sorted_plats else ""

    # 1) Reserve guaranteed floor quotas for secondary platforms (e.g. tx >= 2)
    #    while keeping at least half of sample_size available for the dominant platform.
    max_floor_budget = max(1, sample_size // 2) if sample_size >= 2 else 0
    floor_used = 0
    if "tx" in by_plat and dominant_plat != "tx" and max_floor_budget > 0:
        tx_floor = 2 if sample_size >= 6 else 1
        q = min(tx_floor, len(by_plat["tx"]), max_floor_budget, remaining)
        if q > 0:
            quotas["tx"] = q
            remaining -= q
            floor_used += q

    for plat in GUARANTEED_PLATFORMS:
        if plat == dominant_plat or plat in quotas or plat not in by_plat:
            continue
        if floor_used >= max_floor_budget or remaining <= 0:
            break
        if weights.get(plat, 0.0) >= 0.01:
            q = min(1, len(by_plat[plat]), max_floor_budget - floor_used, remaining)
            if q > 0:
                quotas[plat] = q
                remaining -= q
                floor_used += q

    # 2) Fill remaining slots by listening-habit weights
    for plat, w in sorted_plats:
        if remaining <= 0 or plat not in by_plat:
            continue
        already = quotas.get(plat, 0)
        qualifies = (w >= 0.05) or (sample_size >= 6 and w >= 0.02)
        target_q = max(1, round(sample_size * w)) if qualifies else 0
        need = max(0, target_q - already)
        avail = len(by_plat[plat]) - already
        q = min(need, avail, remaining)
        if q > 0:
            quotas[plat] = already + q
            remaining -= q

    # 3) Backfill any leftover slots from pools in descending habit order
    for plat, _ in sorted_plats:
        if remaining <= 0:
            break
        used = quotas.get(plat, 0)
        avail = len(by_plat.get(plat, [])) - used
        if avail > 0:
            add = min(avail, remaining)
            quotas[plat] = used + add
            remaining -= add

    samples: list[dict] = []
    for plat, q in quotas.items():
        samples.extend(by_plat[plat][:q])
    return samples


NATIVE_DOMAIN_SUFFIXES: dict[str, tuple[str, ...]] = {
    "wy": ("music.126.net",),
    "tx": ("qqmusic.qq.com", "tc.qq.com", "y.qq.com"),
    "kw": ("kuwo.cn",),
    "kg": ("kugou.com",),
    "mg": ("migu.cn", "migucloud.com", "miguvideo.com"),
}


def _check_native_domain(platform: str, raw_url: str) -> tuple[bool | None, str]:
    if not raw_url:
        return None, ""
    if raw_url.startswith("/"):
        return None, "local"
    host = (urllib.parse.urlparse(raw_url).hostname or "").lower()
    if not host or host in ("127.0.0.1", "localhost"):
        return None, host
    expected = NATIVE_DOMAIN_SUFFIXES.get(str(platform or "").lower())
    if not expected:
        return None, host
    if any(host == sfx or host.endswith("." + sfx) for sfx in expected):
        return True, host
    return False, host


_TX_MID_CACHE: dict[str, str] = {}


def _fetch_tx_media_mid(songmid: str, timeout: float = 5.0) -> str:
    mid = str(songmid or "").strip()
    if not mid:
        return ""
    if mid in _TX_MID_CACHE:
        return _TX_MID_CACHE[mid]
    url = (
        "https://c.y.qq.com/v8/fcg-bin/fcg_play_single_song.fcg"
        f"?songmid={urllib.parse.quote(mid)}&tpl=yqq_song_detail&format=json"
    )
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://y.qq.com/"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "ignore"))
        items = d.get("data") or []
        media_mid = ""
        if items and isinstance(items, list) and isinstance(items[0], dict):
            media_mid = str(((items[0].get("file") or {}).get("media_mid")) or "")
        _TX_MID_CACHE[mid] = media_mid
        return media_mid
    except Exception:
        return ""


def _check_tx_media_mid(song_info: dict, raw_url: str) -> bool | None:
    if not raw_url:
        return None
    songmid = str(
        song_info.get("songmid")
        or (song_info.get("meta") or {}).get("songId")
        or song_info.get("id")
        or ""
    ).strip()
    if not songmid:
        return None
    real_mid = _fetch_tx_media_mid(songmid)
    if not real_mid:
        return None
    path_str = urllib.parse.urlparse(raw_url).path
    return (real_mid in path_str) or (songmid in path_str)


def _probe_single_source(
    api_base: str,
    headers: dict[str, str],
    target: dict,
    all_sources: list[dict],
    song_info: dict,
    quality: str,
    verify_audio: bool,
    timeout: float,
) -> dict:
    exclude_ids = [s["id"] for s in all_sources if s["id"] != target["id"]]
    t0 = time.perf_counter()
    try:
        code, data = _http_json(
            "POST",
            f"{api_base}/api/music/url",
            headers=headers,
            payload={
                "songInfo": song_info,
                "quality": quality,
                "enableAutoSwitchApiSource": False,
                "excludeApiSources": exclude_ids,
            },
            timeout=timeout,
        )
    except Exception as e:
        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        msg = str(e).lower()
        reason = "timeout" if ("timed out" in msg or isinstance(e, TimeoutError)) else f"net:{type(e).__name__}"
        return {
            "ok": False,
            "verified": False,
            "reason": reason,
            "ms": elapsed_ms,
            "quality": "",
            "is_lossless": False,
            "bps": 0,
            "total_mb": 0.0,
            "matched_source": None,
        }
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    if code != 200:
        return {
            "ok": False,
            "verified": False,
            "reason": f"http_{code}",
            "ms": elapsed_ms,
            "quality": "",
            "is_lossless": False,
            "bps": 0,
            "total_mb": 0.0,
            "matched_source": None,
        }

    raw_url = str(data.get("url") or (data.get("data") or {}).get("url") or "")
    url = f"{api_base}{raw_url}" if raw_url.startswith("/") else raw_url
    actual_q = str(
        data.get("type")
        or data.get("quality")
        or (data.get("data") or {}).get("type")
        or (data.get("data") or {}).get("quality")
        or ""
    )

    attempts = data.get("attempts") or []
    matched_source = None
    used_id = str(data.get("sourceId") or "")
    used_name = str(data.get("sourceName") or "")
    if not (used_id or used_name) and attempts and isinstance(attempts, list):
        last_ok = next(
            (
                a for a in reversed(attempts)
                if isinstance(a, dict) and (a.get("status") == "success" or a.get("success") or a.get("ok"))
            ),
            None,
        )
        if last_ok:
            used_id = str(last_ok.get("sourceId") or last_ok.get("id") or last_ok.get("apiId") or "")
            used_name = str(last_ok.get("sourceName") or last_ok.get("name") or last_ok.get("apiName") or "")
    if used_id or used_name:
        matched_source = (
            used_id == target["id"]
            or used_name == target["name"]
            or used_id == target["name"]
        )

    plat_name = str(song_info.get("source") or "").lower()
    native_domain, audio_host = _check_native_domain(plat_name, raw_url)
    mid_ok = _check_tx_media_mid(song_info, raw_url) if (native_domain is True and plat_name == "tx") else None

    if not url:
        return {
            "ok": False,
            "verified": False,
            "reason": "empty_url",
            "ms": elapsed_ms,
            "quality": actual_q,
            "is_lossless": False,
            "bps": 0,
            "total_mb": 0.0,
            "matched_source": matched_source,
        }

    if verify_audio:
        chk = _check_audio_url(url, timeout=4.0)
        return {
            "ok": chk["ok"],
            "verified": chk["ok"],
            "reason": chk["reason"],
            "ms": elapsed_ms,
            "quality": actual_q,
            "is_lossless": chk["is_lossless"],
            "bps": chk["bps"],
            "total_mb": chk["total_mb"],
            "matched_source": matched_source,
            "native_domain": native_domain,
            "host": audio_host,
            "mid_ok": mid_ok,
        }

    return {
        "ok": True,
        "verified": False,
        "reason": "skipped",
        "ms": elapsed_ms,
        "quality": actual_q,
        "is_lossless": QUALITY_RANK.get(actual_q, 0) >= 3,
        "bps": 0,
        "total_mb": 0.0,
        "matched_source": matched_source,
        "native_domain": native_domain,
        "host": audio_host,
        "mid_ok": mid_ok,
    }


def _norm_key(name: str) -> str:
    stem = Path(name).stem
    stem = _PREFIX_RE.sub("", stem)
    return _NORM_RE.sub("", stem).lower()


def get_rank_status() -> dict:
    with _RANK_LOCK:
        return dict(_RANK_STATUS)


def get_rank_overview() -> dict:
    with _RANK_LOCK:
        store = _load_store()
        ac = dict(store["auto_rank"])
        last_ts = float(store.get("last_auto_run_ts") or 0)
        interval_sec = max(1, int(ac.get("interval_days", 7))) * 86400
        next_run_at = (
            datetime.fromtimestamp(last_ts + interval_sec).strftime("%Y-%m-%d %H:%M")
            if ac.get("enabled") and last_ts > 0
            else ""
        )
        last_run_at = datetime.fromtimestamp(last_ts).strftime("%Y-%m-%d %H:%M") if last_ts > 0 else ""
        return {
            "status": dict(_RANK_STATUS),
            "active_quality": store.get("active_quality", "flac"),
            "reports": store.get("reports", {}),
            "auto_config": ac,
            "last_auto_run_at": last_run_at,
            "next_auto_run_at": next_run_at,
        }


def update_auto_config(
    enabled: bool,
    interval_days: int = 7,
    quality: str = "flac",
    samples: int = 8,
    verify_audio: bool = True,
    auto_apply: bool = True,
) -> dict:
    if quality not in QUALITY_RANK:
        raise ValueError(f"Unsupported quality: {quality}")
    with _RANK_LOCK:
        store = _load_store()
        was_enabled = bool(store["auto_rank"].get("enabled"))
        store["auto_rank"] = {
            "enabled": bool(enabled),
            "interval_days": max(1, min(90, int(interval_days))),
            "quality": quality,
            "samples": max(3, min(30, int(samples))),
            "verify_audio": bool(verify_audio),
            "auto_apply": bool(auto_apply),
        }
        if enabled and (not was_enabled or float(store.get("last_auto_run_ts") or 0) == 0):
            store["last_auto_run_ts"] = time.time()
        _save_store(store)
    return get_rank_overview()


def run_benchmark(
    sample_size: int = 8,
    quality: str = "flac",
    verify_audio: bool = True,
    probe_timeout: float = 8.0,
    cfg: dict | None = None,
) -> dict:
    if quality not in QUALITY_RANK:
        raise ValueError(f"Unsupported quality: {quality}")
    cfg = cfg if cfg is not None else load_cfg()
    lx_cfg = cfg.get("lx") or {}
    api_base = str(lx_cfg.get("api_base") or "http://127.0.0.1:9527").rstrip("/")
    username = str(lx_cfg.get("username") or "me")
    password = str(lx_cfg.get("password") or "")

    with _RANK_LOCK:
        _RANK_STATUS.update(
            running=True,
            quality=quality,
            progress=0,
            total=0,
            current="登录 lxserver...",
            message="",
            last_error="",
            started_at=_now_str(),
            finished_at="",
        )

    try:
        token = _lx_login(api_base, username, password)
        headers = {"x-user-name": username, "x-user-token": token}

        qs = urllib.parse.urlencode({"username": username})
        code, sdata = _http_json("GET", f"{api_base}/api/custom-source/list?{qs}", headers=headers, timeout=10.0)
        if code != 200:
            raise RuntimeError(f"GET /api/custom-source/list failed (HTTP {code}): {sdata}")
        all_sources = sdata.get("sources") if isinstance(sdata, dict) else sdata
        if not isinstance(all_sources, list):
            raise RuntimeError(f"Unexpected custom-source list format: {type(sdata).__name__}")
        enabled_sources = [s for s in all_sources if isinstance(s, dict) and s.get("enabled", True)]

        habit_weights, pool = _fetch_habit_pool(api_base, headers)
        samples = _pick_samples(habit_weights, pool, sample_size=max(3, sample_size))

        total_steps = len(enabled_sources) * len(samples)
        with _RANK_LOCK:
            _RANK_STATUS["total"] = total_steps

        target_q_rank = QUALITY_RANK[quality]
        is_lossless_target = quality in ("flac", "flac24bit")
        results: list[dict] = []
        exclude_mismatch_detected = False
        step = 0

        for src in enabled_sources:
            sup = set(src.get("supportedSources") or [])
            ok_supported = 0
            tested_supported = 0
            habit_hit_w = 0.0
            habit_total_w = 0.0
            q_hit = 0
            real_lossless_count = 0
            hires_count = 0
            fake_flac_count = 0
            latencies: list[int] = []
            sizes_mb: list[float] = []
            native_ok_count = 0
            proxy_ok_count = 0
            wrong_mid_count = 0
            seen_hosts: set[str] = set()
            by_plat_stat: dict[str, dict[str, int]] = {}
            reasons: Counter[str] = Counter()

            for song in samples:
                step += 1
                plat = song["source"]
                w = habit_weights.get(plat, 0.0)
                habit_total_w += w
                with _RANK_LOCK:
                    _RANK_STATUS.update(
                        progress=step,
                        current=f"[{quality}] {src.get('name', src['id'])} · {plat}",
                    )
                if sup and plat not in sup:
                    reasons["unsupported"] += 1
                    continue

                tested_supported += 1
                ps = by_plat_stat.setdefault(plat, {"ok": 0, "total": 0})
                ps["total"] += 1

                res = _probe_single_source(
                    api_base, headers, src, enabled_sources, song, quality, verify_audio, probe_timeout
                )
                if res["matched_source"] is False:
                    exclude_mismatch_detected = True
                if res["ok"]:
                    ok_supported += 1
                    ps["ok"] += 1
                    habit_hit_w += w
                    latencies.append(res["ms"])
                    if res["total_mb"] > 0:
                        sizes_mb.append(res["total_mb"])
                    if res.get("host"):
                        seen_hosts.add(str(res["host"]))
                    nd = res.get("native_domain")
                    if res.get("mid_ok") is False:
                        wrong_mid_count += 1
                        proxy_ok_count += 1
                        reasons["wrong_mid"] += 1
                    elif nd is True:
                        native_ok_count += 1
                    elif nd is False:
                        proxy_ok_count += 1
                        reasons["cross_domain"] += 1
                    if res["is_lossless"]:
                        real_lossless_count += 1
                    if res["bps"] >= 24:
                        hires_count += 1

                    aq_rank = QUALITY_RANK.get(res["quality"], 0)
                    if quality == "flac24bit":
                        hit = (res["bps"] >= 24) if (verify_audio and res["bps"] > 0) else (aq_rank >= 4)
                        if not hit and verify_audio and not res["is_lossless"]:
                            fake_flac_count += 1
                            reasons["fake_flac"] += 1
                        if hit:
                            q_hit += 1
                    elif quality == "flac":
                        hit = res["is_lossless"] if verify_audio else (aq_rank >= 3)
                        if not hit and verify_audio:
                            fake_flac_count += 1
                            reasons["fake_flac"] += 1
                        if hit:
                            q_hit += 1
                    else:
                        if not res["quality"] or aq_rank >= target_q_rank:
                            q_hit += 1
                else:
                    reasons[res["reason"]] += 1

            rel_ratio = (ok_supported / tested_supported) if tested_supported > 0 else 0.0
            habit_ratio = (habit_hit_w / habit_total_w) if habit_total_w > 0 else 0.0
            med_ms = int(statistics.median(latencies)) if latencies else 0
            speed_ratio = max(0.0, min(1.0, (6000.0 - med_ms) / (6000.0 - 800.0))) if latencies else 0.0
            q_ratio = (q_hit / ok_supported) if ok_supported > 0 else 0.0
            domain_checked = native_ok_count + proxy_ok_count
            if domain_checked > 0:
                native_ratio = native_ok_count / domain_checked
            elif ok_supported > 0:
                native_ratio = 1.0
            else:
                native_ratio = 0.0
            if ok_supported == 0:
                tier_rank, tier_label = 3, "dead"
            elif rel_ratio < 0.4:
                tier_rank, tier_label = 2, "low"
            elif native_ratio >= 0.7:
                tier_rank, tier_label = 0, "native"
            else:
                tier_rank, tier_label = 1, "fallback"

            # 无损榜提高音质达标权重：可靠性 35% + 真无损 30% + 习惯 20% + 速度 15%
            if is_lossless_target:
                score = round(35.0 * rel_ratio + 30.0 * q_ratio + 20.0 * habit_ratio + 15.0 * speed_ratio, 1)
            else:
                score = round(45.0 * rel_ratio + 25.0 * habit_ratio + 20.0 * speed_ratio + 10.0 * q_ratio, 1)
            if wrong_mid_count > 0:
                score = max(0.0, round(score - 10.0 * wrong_mid_count, 1))

            avg_mb = round(statistics.mean(sizes_mb), 1) if sizes_mb else 0.0
            results.append(
                {
                    "id": src["id"],
                    "name": src.get("name") or src["id"],
                    "enabled": True,
                    "supported_platforms": sorted(sup),
                    "score": score,
                    "ok_count": ok_supported,
                    "tested_count": tested_supported,
                    "reliability_pct": round(rel_ratio * 100, 1),
                    "habit_pct": round(habit_ratio * 100, 1),
                    "median_ms": med_ms,
                    "quality_hit_pct": round(q_ratio * 100, 1),
                    "real_lossless_count": real_lossless_count,
                    "hires_count": hires_count,
                    "fake_flac_count": fake_flac_count,
                    "avg_mb": avg_mb,
                    "tier": tier_label,
                    "tier_rank": tier_rank,
                    "native_ok_count": native_ok_count,
                    "proxy_ok_count": proxy_ok_count,
                    "wrong_mid_count": wrong_mid_count,
                    "native_pct": round(native_ratio * 100, 1),
                    "sample_hosts": sorted(seen_hosts)[:3],
                    "by_platform": by_plat_stat,
                    "top_reasons": dict(reasons.most_common(3)),
                }
            )
            extra = f"  flac={real_lossless_count}/{ok_supported}" if is_lossless_target else ""
            print(
                f"  [{len(results):>2}/{len(enabled_sources)}] {src.get('name') or src['id']}: "
                f"tier={tier_label:8s}  score={score:5.1f}  ok={ok_supported}/{tested_supported}  native={native_ok_count}/{domain_checked}{extra}  med={med_ms}ms  {dict(reasons)}",
                flush=True,
            )

        results.sort(key=lambda x: (x.get("tier_rank", 9), -x["score"], -x["ok_count"], x["median_ms"] or 999999))
        for idx, r in enumerate(results, start=1):
            r["rank"] = idx

        report = {
            "generated_at": _now_str(),
            "quality_target": quality,
            "verify_audio": verify_audio,
            "sample_count": len(samples),
            "sample_platforms": dict(Counter(s["source"] for s in samples)),
            "habit_weights": habit_weights,
            "exclude_mismatch_detected": exclude_mismatch_detected,
            "total_sources": len(all_sources),
            "tested_sources": len(results),
            "results": results,
        }

        with _RANK_LOCK:
            store = _load_store()
            store["reports"][quality] = report
            store["active_quality"] = quality
            _save_store(store)
            _RANK_STATUS.update(
                running=False,
                progress=total_steps,
                current="",
                message=f"已完成 {quality} 榜（{len(results)} 个源）",
                finished_at=_now_str(),
            )
        return report
    except Exception as e:
        with _RANK_LOCK:
            _RANK_STATUS.update(
                running=False,
                current="",
                last_error=str(e),
                finished_at=_now_str(),
            )
        raise


def apply_ranking(quality: str | None = None, report: dict | None = None, cfg: dict | None = None) -> dict:
    cfg = cfg if cfg is not None else load_cfg()
    if report is None:
        with _RANK_LOCK:
            store = _load_store()
            q = quality or store.get("active_quality") or "flac"
            report = store["reports"].get(q)
            if not report:
                raise RuntimeError(f"尚无 {q} 榜的测速报告")
            store["active_quality"] = q
            _save_store(store)
    results = report.get("results") or []
    if not results:
        raise RuntimeError("No ranking report available yet")

    lx_cfg = cfg.get("lx") or {}
    api_base = str(lx_cfg.get("api_base") or "http://127.0.0.1:9527").rstrip("/")
    username = str(lx_cfg.get("username") or "me")
    password = str(lx_cfg.get("password") or "")
    token = _lx_login(api_base, username, password)
    headers = {"x-user-name": username, "x-user-token": token}

    ranked_ids = [r["id"] for r in results]
    code, resp = _http_json(
        "POST",
        f"{api_base}/api/custom-source/reorder",
        headers=headers,
        payload={"username": username, "sourceIds": ranked_ids},
        timeout=10.0,
    )
    if code != 200 or resp.get("success") is False:
        raise RuntimeError(f"lxserver reorder failed (HTTP {code}): {resp}")

    _, local_items = sources_sync.scan_sources(cfg, include_paths=False)
    standalone = [it for it in local_items if not it["is_relay"]]
    by_norm: dict[str, list[str]] = {}
    for it in standalone:
        by_norm.setdefault(_norm_key(it["filename"]), []).append(it["filename"])
        meta_n = _norm_key(it["meta"].get("name") or "")
        if meta_n:
            by_norm.setdefault(meta_n, []).append(it["filename"])

    ordered_local: list[str] = []
    used: set[str] = set()
    for r in results:
        candidates = by_norm.get(_norm_key(r["id"]), []) + by_norm.get(_norm_key(r["name"]), [])
        for fn in candidates:
            if fn not in used:
                ordered_local.append(fn)
                used.add(fn)
    sources_sync.reorder_sources(ordered_local)

    return {
        "ok": True,
        "quality": report.get("quality_target", ""),
        "lxserver_reordered": len(ranked_ids),
        "local_matched": len(ordered_local),
        "local_total": len(standalone),
    }


def start_benchmark_bg(
    sample_size: int = 8,
    quality: str = "flac",
    verify_audio: bool = True,
    auto_apply: bool = False,
) -> tuple[bool, str]:
    if quality not in QUALITY_RANK:
        return False, f"不支持的音质：{quality}"
    with _RANK_LOCK:
        if _RANK_STATUS.get("running"):
            return False, "正在测速评分中，请稍候"

    def _job():
        try:
            rep = run_benchmark(sample_size=sample_size, quality=quality, verify_audio=verify_audio)
            if auto_apply:
                apply_ranking(report=rep)
        except Exception:
            pass

    threading.Thread(target=_job, daemon=True, name="SourceRanker").start()
    return True, f"已开始 {quality} 榜测速"


def _auto_rank_loop():
    while True:
        time.sleep(60)
        try:
            with _RANK_LOCK:
                if _RANK_STATUS.get("running"):
                    continue
                store = _load_store()
                ac = store["auto_rank"]
                if not ac.get("enabled"):
                    continue
                interval_sec = max(1, int(ac.get("interval_days", 7))) * 86400
                last_ts = float(store.get("last_auto_run_ts") or 0)
                now = time.time()
                if last_ts == 0:
                    store["last_auto_run_ts"] = now
                    _save_store(store)
                    continue
                if now - last_ts < interval_sec:
                    continue
                store["last_auto_run_ts"] = now
                _save_store(store)
            print(f"[AutoRank] starting scheduled {ac.get('quality', 'flac')} benchmark...", flush=True)
            rep = run_benchmark(
                sample_size=int(ac.get("samples", 8)),
                quality=str(ac.get("quality", "flac")),
                verify_audio=bool(ac.get("verify_audio", True)),
            )
            if ac.get("auto_apply", True):
                apply_ranking(report=rep)
        except Exception as e:
            print(f"[AutoRank] error: {e}", flush=True)


def start_auto_rank_scheduler_bg() -> tuple[bool, str]:
    global _AUTO_THREAD
    if _AUTO_THREAD is not None and _AUTO_THREAD.is_alive():
        return True, "already running"
    _load_store()
    t = threading.Thread(target=_auto_rank_loop, daemon=True, name="SourceAutoRanker")
    t.start()
    _AUTO_THREAD = t
    return True, "auto-rank scheduler started"


def main():
    parser = argparse.ArgumentParser(description="Score and rank lxserver custom sources by reliability + habit")
    parser.add_argument("--samples", type=int, default=8, help="Number of playlist tracks to probe")
    parser.add_argument("--quality", default="flac", choices=list(QUALITY_RANK.keys()))
    parser.add_argument("--no-verify", action="store_true", help="Skip HTTP Range audio check")
    parser.add_argument("--apply", action="store_true", help="Apply new order to lxserver and sources_sync")
    parser.add_argument("--apply-last", action="store_true", help="Apply saved report without re-probing")
    args = parser.parse_args()

    if args.apply_last:
        print(json.dumps(apply_ranking(quality=args.quality), ensure_ascii=False, indent=2))
        return

    report = run_benchmark(sample_size=args.samples, quality=args.quality, verify_audio=not args.no_verify)
    print(f"Habit weights: {report['habit_weights']}")
    print(f"Samples: {report['sample_count']} ({report['sample_platforms']}), Target quality: {report['quality_target']}")
    if report.get("exclude_mismatch_detected"):
        print("WARN: excludeApiSources mismatch detected!")
    print("-" * 86)
    print(f"{'#':>2}  {'Score':>5}  {'OK/Tot':>6}  {'QHit':>5}  {'Flac':>5}  {'MB':>5}  {'MedMS':>6}  Name")
    print("-" * 86)
    for r in report["results"]:
        print(
            f"{r['rank']:>2}  {r['score']:>5.1f}  {r['ok_count']:>2}/{r['tested_count']:<3}  "
            f"{r['quality_hit_pct']:>4.0f}%  {r['real_lossless_count']:>2}/{r['ok_count']:<2}  "
            f"{r['avg_mb']:>4.1f}  {r['median_ms']:>5}ms  {r['name']}"
        )
    if args.apply:
        print("\nApplying ranking...")
        print(json.dumps(apply_ranking(report=report), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()