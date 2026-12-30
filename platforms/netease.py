import re
import time
from difflib import SequenceMatcher
import requests
from common import clean_music_u
from models import Track


def _fmt_duration(ms: int | None) -> str:
    if not ms:
        return ""
    sec = int(ms) // 1000
    return f"{sec // 60:02d}:{sec % 60:02d}"


def _interval_to_sec(interval: str | None) -> int | None:
    if not interval or ":" not in interval:
        return None
    parts = interval.strip().split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except ValueError:
        return None
    return None


def _norm_title(s: str) -> str:
    s = s.lower().strip()
    s = re.sub(r"[\(（\[【].*?[\)）\]】]", "", s)
    s = re.sub(r"[\s\-_·.,，。!！?？'\"“”’《》]+", "", s)
    return s


def _split_singers(s: str) -> list[str]:
    s = s.lower().replace("（", "(").replace("）", ")")
    parts = re.split(r"[、/&＆,，]+", s)
    return [re.sub(r"\s+", "", p) for p in parts if p.strip()]


def _parse_song(s: dict) -> Track:
    artists = "、".join(str(a.get("name")) for a in (s.get("ar") or []) if a and a.get("name"))
    al = s.get("al") or {}
    return Track(
        source="wy",
        songmid=str(s["id"]),
        name=str(s.get("name") or ""),
        singer=artists,
        album=str(al.get("name") or ""),
        interval=_fmt_duration(s.get("dt")),
        pic_url=al.get("picUrl") or "",
    )


class NeteasePlatform:
    def __init__(self, api_base: str, music_u: str = ""):
        self.api_base = api_base.rstrip("/")
        self.session = requests.Session()
        mu = clean_music_u(music_u)
        if mu:
            self.session.headers.update({"Cookie": f"MUSIC_U={mu};"})

    def _ts(self) -> int:
        return int(time.time() * 1000)

    def qr_start(self) -> dict:
        """创建网易云扫码登录二维码（使用干净会话，不带旧 Cookie）"""
        s = requests.Session()
        r_key = s.get(f"{self.api_base}/login/qr/key", params={"timestamp": self._ts()}, timeout=15)
        r_key.raise_for_status()
        unikey = (r_key.json().get("data") or {}).get("unikey")
        if not unikey:
            raise RuntimeError(f"获取二维码 key 失败：{r_key.text[:200]}")

        r_img = s.get(
            f"{self.api_base}/login/qr/create",
            params={"key": unikey, "qrimg": "true", "timestamp": self._ts()},
            timeout=15,
        )
        r_img.raise_for_status()
        data = r_img.json().get("data") or {}
        return {
            "key": unikey,
            "qrimg": data.get("qrimg") or "",
            "qrurl": data.get("qrurl") or "",
        }

    def qr_check(self, key: str) -> dict:
        """检查二维码状态：800过期 / 801待扫 / 802待确认 / 803成功"""
        s = requests.Session()
        r = s.get(
            f"{self.api_base}/login/qr/check",
            params={"key": key, "noCookie": "true", "timestamp": self._ts()},
            timeout=15,
        )
        data = r.json()
        code = data.get("code")
        out = {
            "code": code,
            "message": data.get("message") or "",
            "nickname": data.get("nickname") or "",
        }
        if code == 803:
            cookie_str = str(data.get("cookie") or "")
            out["music_u"] = clean_music_u(cookie_str)
        return out

    def get_account_info(self) -> dict:
        r = self.session.get(
            f"{self.api_base}/user/account",
            params={"timestamp": self._ts()},
            timeout=10,
        )
        r.raise_for_status()
        acc = r.json()
        prof = acc.get("profile") or {}
        uid = prof.get("userId") or (acc.get("account") or {}).get("id")
        if not uid or not prof.get("userId"):
            return {"ok": False, "message": "Cookie 已失效或未登录"}
        return {
            "ok": True,
            "userId": str(uid),
            "nickname": prof.get("nickname") or "网易云用户",
        }

    def get_uid(self) -> str:
        info = self.get_account_info()
        if not info.get("ok"):
            raise RuntimeError(f"获取网易云 UID 失败（可能 MUSIC_U 已过期）: {info.get('message')}")
        return info["userId"]

    def get_daily_recommend(self) -> list[Track]:
        r = self.session.get(
            f"{self.api_base}/recommend/songs",
            params={"timestamp": self._ts()},
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        if data.get("code") != 200:
            raise RuntimeError(f"拉取日推失败（可能 MUSIC_U 已过期）: {data}")
        songs = data.get("data", {}).get("dailySongs", [])
        return [_parse_song(s) for s in songs]

    def list_user_playlists(self, limit: int = 200) -> list[dict]:
        uid = self.get_uid()
        r = self.session.get(
            f"{self.api_base}/user/playlist",
            params={"uid": uid, "limit": limit, "timestamp": self._ts()},
            timeout=20,
        )
        r.raise_for_status()
        pls = r.json().get("playlist") or []
        result = []
        first_owned_seen = False
        for p in pls:
            creator_id = str((p.get("creator") or {}).get("userId") or "")
            owned = (creator_id == uid) and (not p.get("subscribed", False))
            is_liked = False
            if owned and not first_owned_seen:
                is_liked = True
                first_owned_seen = True
            result.append({
                "id": str(p["id"]),
                "name": str(p.get("name") or ""),
                "trackCount": int(p.get("trackCount") or 0),
                "owned": owned,
                "is_liked": is_liked,
            })
        return result

    def get_liked_playlist_id(self) -> str:
        uid = self.get_uid()
        r2 = self.session.get(
            f"{self.api_base}/user/playlist",
            params={"uid": uid, "limit": 5, "timestamp": self._ts()},
            timeout=15,
        )
        r2.raise_for_status()
        pls = r2.json().get("playlist") or []
        if not pls:
            raise RuntimeError("未找到网易云歌单列表")
        return str(pls[0]["id"])

    def create_playlist(self, name: str, privacy: int = 0) -> str:
        r = self.session.post(
            f"{self.api_base}/playlist/create",
            params={"name": name, "privacy": privacy, "timestamp": self._ts()},
            timeout=15,
        )
        r.raise_for_status()
        data = r.json()
        if data.get("code") != 200:
            raise RuntimeError(f"创建网易云歌单「{name}」失败: {data}")
        return str(data.get("id") or (data.get("playlist") or {}).get("id"))

    def get_playlist_track_ids(self, pid: str) -> list[str]:
        r = self.session.get(
            f"{self.api_base}/playlist/detail",
            params={"id": pid, "timestamp": self._ts()},
            timeout=20,
        )
        r.raise_for_status()
        data = r.json()
        if data.get("code") != 200:
            raise RuntimeError(f"读取网易云歌单 {pid} 失败: {data}")
        track_ids = (data.get("playlist") or {}).get("trackIds") or []
        return [str(t["id"]) for t in track_ids]

    def get_tracks_by_ids(self, track_ids: list[str]) -> list[Track]:
        result: list[Track] = []
        for i in range(0, len(track_ids), 200):
            batch = ",".join(track_ids[i : i + 200])
            r = self.session.get(
                f"{self.api_base}/song/detail",
                params={"ids": batch, "timestamp": self._ts()},
                timeout=20,
            )
            r.raise_for_status()
            data = r.json()
            if data.get("code") != 200:
                raise RuntimeError(f"获取歌曲详情失败: {data}")
            for s in data.get("songs") or []:
                result.append(_parse_song(s))
            time.sleep(0.3)
        return result

    def _query_songs(self, kw: str) -> list[dict]:
        """优先用 /cloudsearch，遇到 405/429/5xx 自动退避重试，单曲失败不炸全局"""
        for endpoint in ("/cloudsearch", "/search"):
            for attempt in range(2):
                try:
                    r = self.session.get(
                        f"{self.api_base}{endpoint}",
                        params={"keywords": kw, "type": 1, "limit": 5, "timestamp": self._ts()},
                        timeout=15,
                    )
                    if r.status_code in (405, 429) or r.status_code >= 500:
                        time.sleep(1.5 + attempt * 1.5)
                        continue
                    r.raise_for_status()
                    data = r.json()
                    return (data.get("result") or {}).get("songs") or []
                except Exception as e:
                    print(f"    [搜索重试] {endpoint} ({kw}) -> {e}")
                    time.sleep(1.2)
        print(f"    [搜索跳过] {kw} 多次请求被拒，暂时跳过该曲。")
        return []

    def search_song(self, name: str, singer: str, interval: str = "") -> dict | None:
        """严格跨源匹配：歌名相似度 + 精确歌手匹配 + 时长<=10s；宁可跳过不瞎配"""
        src_title = _norm_title(name)
        src_singers = _split_singers(singer)
        src_sec = _interval_to_sec(interval)
        if not src_title:
            return None

        queries = [f"{name} {' '.join(src_singers[:2])}".strip(), name.strip()]
        seen_ids = set()
        best = None
        best_score = -1.0

        for kw in queries:
            songs = self._query_songs(kw)
            for s in songs:
                sid = str(s.get("id", ""))
                if not sid or sid in seen_ids:
                    continue
                seen_ids.add(sid)

                cand_name = str(s.get("name") or "")
                cand_title = _norm_title(cand_name)
                cand_artists = [str(a.get("name")) for a in (s.get("artists") or s.get("ar") or []) if a and a.get("name")]
                cand_singer_str = "、".join(cand_artists)
                cand_singers = _split_singers(cand_singer_str)
                cand_ms = s.get("duration") or s.get("dt")
                cand_sec = int(cand_ms) // 1000 if cand_ms else None

                if cand_title == src_title:
                    title_score = 100.0
                else:
                    ratio = SequenceMatcher(None, src_title, cand_title).ratio()
                    if ratio < 0.78:
                        continue
                    title_score = ratio * 80.0

                singer_score = 0.0
                if src_singers:
                    matched = False
                    for a in src_singers:
                        for b in cand_singers:
                            if a and b and (a == b or re.sub(r"\(.*?\)", "", a) == re.sub(r"\(.*?\)", "", b)):
                                matched = True
                                break
                        if matched:
                            break
                    if not matched:
                        continue
                    singer_score = 50.0

                dur_score = 0.0
                if src_sec is not None and cand_sec is not None:
                    diff = abs(src_sec - cand_sec)
                    if diff > 10:
                        continue
                    if diff <= 5:
                        dur_score = 30.0
                    else:
                        dur_score = 15.0

                total = title_score + singer_score + dur_score
                if total > best_score:
                    best_score = total
                    best = {
                        "id": sid,
                        "name": cand_name,
                        "singer": cand_singer_str,
                        "interval": _fmt_duration(cand_ms),
                    }
            time.sleep(0.8)
            if best is not None:
                break

        return best

    def search_song_id(self, name: str, singer: str, interval: str = "") -> str | None:
        m = self.search_song(name, singer, interval)
        return m["id"] if m else None

    def modify_playlist_tracks(self, pid: str, op: str, track_ids: list[str]):
        if not track_ids:
            return
        for i in range(0, len(track_ids), 50):
            batch_list = track_ids[i : i + 50]
            batch = ",".join(batch_list)
            r = self.session.post(
                f"{self.api_base}/playlist/tracks",
                params={"op": op, "pid": pid, "tracks": batch, "timestamp": self._ts()},
                timeout=20,
            )
            r.raise_for_status()
            data = r.json()
            body = data.get("body") if isinstance(data.get("body"), dict) else data
            code = body.get("code", data.get("code"))
            if code != 200 and not (op == "add" and code == 502):
                raise RuntimeError(f"网易云歌单 {pid} {op} 失败: {data}")
            print(f"    [网易云] {op} {len(batch_list)} 首 -> code={code}")
            time.sleep(0.8)