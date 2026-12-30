import json
import time
from pathlib import Path
import requests
from models import Track


def _to_lx_music_info(t: Track) -> dict:
    return {
        "id": f"{t.source}_{t.songmid}",
        "name": t.name,
        "singer": t.singer,
        "source": t.source,
        "interval": t.interval or None,
        "meta": {
            "songId": t.songmid,
            "albumName": t.album or "",
            "picUrl": t.pic_url or None,
            "qualitys": [],
            "_qualitys": {},
        },
    }


def _from_lx_music_info(item: dict) -> Track:
    meta = item.get("meta") or {}
    song_id = meta.get("songId")
    if song_id is None:
        raw_id = str(item.get("id", ""))
        song_id = raw_id.split("_", 1)[1] if "_" in raw_id else raw_id
    return Track(
        source=str(item.get("source", "")),
        songmid=str(song_id),
        name=str(item.get("name", "")),
        singer=str(item.get("singer", "")),
        album=str(meta.get("albumName") or ""),
        interval=str(item.get("interval") or ""),
        pic_url=str(meta.get("picUrl") or ""),
    )


class LxServerTarget:
    def __init__(self, api_base: str, username: str, password: str, backup_dir: Path | None = None):
        self.api_base = api_base.rstrip("/")
        self.username = username
        self.password = password
        self.backup_dir = Path(backup_dir) if backup_dir else None
        self.session = requests.Session()
        self.token: str | None = None

    def login(self):
        r = self.session.post(
            f"{self.api_base}/api/user/login",
            json={"username": self.username, "password": self.password},
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        if not data.get("success") or not data.get("token"):
            raise RuntimeError(f"lxserver 登录失败，请检查用户名和密码: {data}")
        self.token = data["token"]
        self.session.headers.update({
            "x-user-name": self.username,
            "x-user-token": self.token,
        })

    def get_list_data(self) -> dict:
        r = self.session.get(f"{self.api_base}/api/user/list", timeout=15)
        r.raise_for_status()
        data = r.json()
        if not isinstance(data, dict):
            raise RuntimeError(f"GET /api/user/list 返回异常结构: {type(data)}")
        return data

    def _backup(self, data: dict):
        if self.backup_dir:
            self.backup_dir.mkdir(parents=True, exist_ok=True)
            (self.backup_dir / "last_lx_backup.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=2), "utf-8"
            )

    def _post_list_data(self, data: dict):
        r = self.session.post(f"{self.api_base}/api/user/list", json=data, timeout=30)
        r.raise_for_status()
        res = r.json()
        if not res.get("success"):
            raise RuntimeError(f"POST /api/user/list 写入失败: {res}")

    def list_all_playlists(self) -> dict:
        data = self.get_list_data()
        user_pls = []
        for p in data.get("userList") or []:
            user_pls.append({
                "id": str(p.get("id") or ""),
                "name": str(p.get("name") or ""),
                "count": len(p.get("list") or []),
                "source": p.get("source"),
                "sourceListId": p.get("sourceListId"),
            })
        return {
            "love_count": len(data.get("loveList") or []),
            "default_count": len(data.get("defaultList") or []),
            "user_list": user_pls,
            "raw": data,
        }

    def replace_tracks(self, playlist_name: str, tracks: list[Track], playlist_id: str = "userlist_sync_daily_wy"):
        if not tracks:
            raise RuntimeError("拒绝用空歌单覆盖 lxserver（请检查网易云登录状态）")
        data = self.get_list_data()
        self._backup(data)
        data.setdefault("defaultList", [])
        data.setdefault("loveList", [])
        user_list = data.setdefault("userList", [])

        music_items = [_to_lx_music_info(t) for t in tracks]
        now_ms = int(time.time() * 1000)
        target = next(
            (p for p in user_list if p.get("id") == playlist_id or p.get("name") == playlist_name),
            None,
        )
        if target is None:
            user_list.insert(0, {
                "id": playlist_id,
                "name": playlist_name,
                "source": None,
                "sourceListId": None,
                "locationUpdateTime": now_ms,
                "list": music_items,
            })
            action = "新建"
        else:
            target["name"] = playlist_name
            target["list"] = music_items
            target["locationUpdateTime"] = now_ms
            action = "更新"

        self._post_list_data(data)
        return action

    def get_tracks(self, lx_target: str, playlist_name: str = "") -> tuple[list[Track], dict]:
        data = self.get_list_data()
        if lx_target == "loveList":
            raw_items = data.get("loveList") or []
            return [_from_lx_music_info(x) for x in raw_items], data

        user_list = data.get("userList") or []
        pl = next((p for p in user_list if p.get("name") == playlist_name), None)
        if pl is None:
            return [], data
        if pl.get("source") or pl.get("sourceListId"):
            print(f"    ⚠️ 注意：歌单「{playlist_name}」带有 source={pl.get('source')}，可能被 lxserver 自带的网络歌单自动更新覆盖！")
        return [_from_lx_music_info(x) for x in (pl.get("list") or [])], data

    def apply_diff(
        self,
        data: dict,
        lx_target: str,
        playlist_name: str,
        to_add_tracks: list[Track],
        to_remove_ncm_ids: set[str],
        lx_key_to_ncm: dict[str, str],
    ):
        if not to_add_tracks and not to_remove_ncm_ids:
            return

        self._backup(data)
        data.setdefault("defaultList", [])
        data.setdefault("loveList", [])
        user_list = data.setdefault("userList", [])

        if lx_target == "loveList":
            list_id = "love"
            items = data["loveList"]
        else:
            pl = next((p for p in user_list if p.get("name") == playlist_name), None)
            if pl is None:
                pl = {
                    "id": f"userlist_bisync_{int(time.time())}",
                    "name": playlist_name,
                    "source": None,
                    "sourceListId": None,
                    "locationUpdateTime": int(time.time() * 1000),
                    "list": [_to_lx_music_info(t) for t in to_add_tracks],
                }
                user_list.insert(0, pl)
                self._post_list_data(data)
                print(f"    [洛雪] 已新建歌单「{playlist_name}」并写入 +{len(to_add_tracks)} 首。")
                return
            list_id = str(pl["id"])
            items = pl.setdefault("list", [])

        removed_count = 0
        if to_remove_ncm_ids:
            remove_song_ids = []
            for item in items:
                t = _from_lx_music_info(item)
                ncm_id = t.songmid if t.source == "wy" else lx_key_to_ncm.get(t.key())
                if ncm_id and ncm_id in to_remove_ncm_ids:
                    remove_song_ids.append(str(item["id"]))
            if remove_song_ids:
                r = self.session.post(
                    f"{self.api_base}/api/music/user/list/remove",
                    json={"listId": list_id, "songIds": remove_song_ids},
                    timeout=20,
                )
                r.raise_for_status()
                removed_count = len(remove_song_ids)

        added_count = 0
        if to_add_tracks:
            existing_ncm_ids = set()
            existing_raw_ids = set()
            for item in items:
                existing_raw_ids.add(str(item.get("id", "")))
                t = _from_lx_music_info(item)
                ncm_id = t.songmid if t.source == "wy" else lx_key_to_ncm.get(t.key())
                if ncm_id:
                    existing_ncm_ids.add(ncm_id)

            music_infos = []
            for t in to_add_tracks:
                raw_id = f"{t.source}_{t.songmid}"
                if t.songmid in existing_ncm_ids or raw_id in existing_raw_ids:
                    continue
                music_infos.append(_to_lx_music_info(t))
            if music_infos:
                r = self.session.post(
                    f"{self.api_base}/api/music/user/list/add",
                    json={"listId": list_id, "musicInfos": music_infos, "location": "top"},
                    timeout=20,
                )
                r.raise_for_status()
                added_count = len(music_infos)

        print(f"    [洛雪] 增量更新完成（listId={list_id}）：+{added_count} / -{removed_count} 首。")