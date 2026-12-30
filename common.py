import json
import os
import shutil
from pathlib import Path
import yaml

BASE_DIR = Path(__file__).resolve().parent
CFG_PATH = BASE_DIR / "config.yaml"
STATE_PATH = BASE_DIR / "sync_state.json"
SCHED_STATE_PATH = BASE_DIR / "scheduler_state.json"
LOCK_FILE = BASE_DIR / "sync.lock"

DEFAULT_CONFIG = {
    "ncm": {
        "api_base": "http://127.0.0.1:3000",
        "music_u": "",
    },
    "lx": {
        "api_base": "http://127.0.0.1:9527",
        "username": "me",
        "password": "",
        "daily_playlist_name": "网易云·每日推荐",
    },
    "scheduler": {
        "enabled": True,
        "daily_time": "07:00",
        "bi_interval_minutes": 20,
    },
    "bi_sync": [],
}


def load_cfg(create_if_missing: bool = False) -> dict:
    if not CFG_PATH.exists():
        cfg = json.loads(json.dumps(DEFAULT_CONFIG))
        if os.environ.get("NCM_API_BASE"):
            cfg["ncm"]["api_base"] = os.environ["NCM_API_BASE"]
        if os.environ.get("LX_API_BASE"):
            cfg["lx"]["api_base"] = os.environ["LX_API_BASE"]
        if os.environ.get("LX_USERNAME"):
            cfg["lx"]["username"] = os.environ["LX_USERNAME"]
        if os.environ.get("LX_PASSWORD"):
            cfg["lx"]["password"] = os.environ["LX_PASSWORD"]
        if create_if_missing:
            save_cfg(cfg, backup=False)
        return cfg
    data = yaml.safe_load(CFG_PATH.read_text("utf-8")) or {}
    return data


def save_cfg(cfg: dict, backup: bool = True):
    if backup and CFG_PATH.exists():
        shutil.copy2(CFG_PATH, CFG_PATH.with_suffix(".yaml.bak"))
    tmp = CFG_PATH.with_suffix(".yaml.tmp")
    tmp.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), "utf-8")
    os.replace(tmp, CFG_PATH)


def get_log_dir(cfg: dict | None = None) -> Path:
    env_dir = os.environ.get("MUSIC_HUB_LOG_DIR")
    if env_dir:
        p = Path(env_dir)
    else:
        cfg_dir = ((cfg or {}).get("paths") or {}).get("log_dir")
        if cfg_dir:
            p = Path(cfg_dir)
            if not p.is_absolute():
                p = BASE_DIR / p
        else:
            p = BASE_DIR / "logs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def get_backup_dir(cfg: dict | None = None) -> Path:
    return get_log_dir(cfg)


def clean_music_u(raw: str) -> str:
    s = (raw or "").strip()
    if "MUSIC_U=" in s:
        s = s.split("MUSIC_U=", 1)[1]
    return s.split(";", 1)[0].strip().strip('"').strip("'")


def load_json_safe(path: Path, default: dict) -> dict:
    if not path.exists():
        return json.loads(json.dumps(default))
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return json.loads(json.dumps(default))


def atomic_write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, path)