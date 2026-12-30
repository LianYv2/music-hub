from common import load_cfg, get_backup_dir
from platforms.netease import NeteasePlatform
from targets.lx import LxServerTarget


def main():
    cfg = load_cfg()
    music_u = str((cfg.get("ncm") or {}).get("music_u") or "").strip()
    if not music_u:
        raise RuntimeError("尚未配置网易云登录态（MUSIC_U），请先在控制台扫码登录。")

    print("1/3 正在拉取网易云每日推荐...")
    ncm = NeteasePlatform(cfg["ncm"]["api_base"], music_u)
    tracks = ncm.get_daily_recommend()
    print(f"    拉取成功，共 {len(tracks)} 首。")

    print("2/3 正在登录 lxserver...")
    lx = LxServerTarget(
        cfg["lx"]["api_base"],
        cfg["lx"]["username"],
        cfg["lx"]["password"],
        backup_dir=get_backup_dir(cfg),
    )
    lx.login()

    playlist_name = cfg["lx"].get("daily_playlist_name") or "网易云·每日推荐"
    print(f"3/3 正在写入歌单「{playlist_name}」...")
    action = lx.replace_tracks(playlist_name, tracks)
    print(f"✅ 已{action}歌单「{playlist_name}」，共写入 {len(tracks)} 首！")


if __name__ == "__main__":
    main()