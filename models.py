from dataclasses import dataclass, asdict


@dataclass
class Track:
    source: str         # 'wy' | 'tx' | 'kg' | 'kw' | 'mg'
    songmid: str        # 平台歌曲 ID
    name: str
    singer: str
    album: str = ""
    interval: str = ""  # 时长，格式如 "03:45"
    pic_url: str = ""   # 专辑封面 URL

    def key(self) -> str:
        return f"{self.source}:{self.songmid}"

    def to_dict(self) -> dict:
        return asdict(self)