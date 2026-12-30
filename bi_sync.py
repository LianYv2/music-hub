import os
import sys
import time
from common import LOCK_FILE, STATE_PATH, atomic_write_json, get_backup_dir, load_cfg, load_json_safe
from platforms.netease import NeteasePlatform
from targets.lx import LxServerTarget


def acquire_lock():
    if LOCK_FILE.exists():
        age = time.time() - LOCK_FILE.stat().st_mtime
        if age < 300:
            raise RuntimeError("上一次同步任务仍在运行，本次跳过。")
        LOCK_FILE.unlink(missing_ok=True)
    LOCK_FILE.write_text(str(os.getpid()), "utf-8")


def release_lock():
    LOCK_FILE.unlink(missing_ok=True)


def sync_one_playlist(rule: dict, ncm: NeteasePlatform, lx: LxServerTarget, state: dict, dry_run: bool):
    name = rule["name"]
    lx_target = rule.get("lx_target", "userList")
    lx_name = rule.get("lx_name", name)
    ncm_pid = str(rule["ncm_pid"])
    if ncm_pid == "AUTO_LIKED":
        ncm_pid = ncm.get_liked_playlist_id()

    print(f"\n=== 同步规则：{name}（洛雪:{lx_target}/{lx_name} ↔ 网易云:{ncm_pid}）===")

    ncm_ids_ordered = ncm.get_playlist_track_ids(ncm_pid)
    ncm_set = set(ncm_ids_ordered)
    lx_tracks, lx_data = lx.get_tracks(lx_target, lx_name)

    id_map: dict[str, str] = state.setdefault("id_map", {})
    miss_cache: dict[str, float] = state.setdefault("miss_cache", {})
    now_ts = time.time()
    lx_set = set()
    unmatched = []
    for t in lx_tracks:
        if t.source == "wy":
            lx_set.add(t.songmid)
        else:
            key = t.key()
            mapped = id_map.get(key)
            if not mapped:
                last_miss = miss_cache.get(key, 0)
                if now_ts - last_miss < 7 * 86400:
                    unmatched.append(f"{t.name} - {t.singer} ({t.interval}) [{key}]")
                    continue
                match = ncm.search_song(t.name, t.singer, t.interval)
                if match:
                    mapped = match["id"]
                    id_map[key] = mapped
                    miss_cache.pop(key, None)
                    print(
                        f"    [跨源匹配] {t.name} - {t.singer} ({t.interval}) [{key}] "
                        f"-> {match['name']} - {match['singer']} ({match['interval']}) [wy:{mapped}]"
                    )
                else:
                    miss_cache[key] = now_ts
            if mapped:
                lx_set.add(mapped)
            else:
                unmatched.append(f"{t.name} - {t.singer} ({t.interval}) [{key}]")

    if unmatched:
        print(f"    [跳过未匹配] {len(unmatched)} 首（宁可跳过不瞎配，保留在洛雪不删）：{unmatched[:5]}")

    pl_state = state.setdefault("playlists", {}).get(name)
    base = set(pl_state.get("base", [])) if pl_state else set()
    print(f"    当前数量：基线={len(base)} | 洛雪(可映射)={len(lx_set)} | 网易云={len(ncm_set)}")

    if not pl_state:
        to_ncm_add = sorted(lx_set - ncm_set)
        to_lx_add_ids = [i for i in ncm_ids_ordered if i not in lx_set]
        print(f"    [首次初始化基线] 准备补齐：推往网易云 +{len(to_ncm_add)} 首，拉回洛雪 +{len(to_lx_add_ids)} 首（不执行任何删除）")
        if dry_run:
            print("    [DRY-RUN] 预览模式，未实际写入。")
            return
        if to_ncm_add:
            ncm.modify_playlist_tracks(ncm_pid, "add", to_ncm_add)
        if to_lx_add_ids:
            add_tracks = ncm.get_tracks_by_ids(to_lx_add_ids)
            lx.apply_diff(lx_data, lx_target, lx_name, add_tracks, set(), id_map)
        state["playlists"][name] = {"base": sorted(ncm_set | lx_set)}
        return

    lx_added = lx_set - base
    lx_removed = base - lx_set
    ncm_added = ncm_set - base
    ncm_removed = base - ncm_set

    to_ncm_add = sorted(lx_added - ncm_set)
    to_ncm_del = sorted((lx_removed & ncm_set) - ncm_added)
    to_lx_add_ids = [i for i in ncm_ids_ordered if i in (ncm_added - lx_set)]
    to_lx_del = (ncm_removed & lx_set) - lx_added

    print(f"    [差异] 网易云: +{len(to_ncm_add)} / -{len(to_ncm_del)} | 洛雪: +{len(to_lx_add_ids)} / -{len(to_lx_del)}")
    if not any((to_ncm_add, to_ncm_del, to_lx_add_ids, to_lx_del)):
        print("    两边完全一致，无需同步。")
        return

    if len(base) > 0 and (len(ncm_set) == 0 or len(lx_set) == 0):
        print("    🛑 [熔断] 检测到某一侧歌单突然变空，已中止本次同步！")
        return
    limit = max(3, int(len(base) * 0.25))
    if len(to_ncm_del) > limit or len(to_lx_del) > limit:
        print(f"    🛑 [熔断] 单次待删除数量超过安全阈值 ({limit})，已中止！")
        return

    if dry_run:
        print("    [DRY-RUN] 预览模式，未实际写入。")
        return

    if to_ncm_add:
        ncm.modify_playlist_tracks(ncm_pid, "add", to_ncm_add)
    if to_ncm_del:
        ncm.modify_playlist_tracks(ncm_pid, "del", to_ncm_del)
    if to_lx_add_ids or to_lx_del:
        add_tracks = ncm.get_tracks_by_ids(to_lx_add_ids) if to_lx_add_ids else []
        lx.apply_diff(lx_data, lx_target, lx_name, add_tracks, to_lx_del, id_map)

    new_base = (base | set(to_ncm_add) | set(to_lx_add_ids)) - set(to_ncm_del) - to_lx_del
    state["playlists"][name] = {"base": sorted(new_base)}
    print(f"    ✅ 规则「{name}」同步完成，最新基线 {len(new_base)} 首。")


def main():
    dry_run = "--dry-run" in sys.argv
    acquire_lock()
    try:
        cfg = load_cfg()
        music_u = str((cfg.get("ncm") or {}).get("music_u") or "").strip()
        if not music_u:
            raise RuntimeError("尚未配置网易云登录态（MUSIC_U），请先在控制台扫码登录。")

        rules = cfg.get("bi_sync") or []
        if not rules:
            print("config.yaml 里还没有配置 bi_sync 规则，请在控制台的「歌单绑定向导」中勾选。")
            return

        ncm = NeteasePlatform(cfg["ncm"]["api_base"], music_u)
        lx = LxServerTarget(
            cfg["lx"]["api_base"],
            cfg["lx"]["username"],
            cfg["lx"]["password"],
            backup_dir=get_backup_dir(cfg),
        )
        lx.login()

        state = load_json_safe(STATE_PATH, {"playlists": {}, "id_map": {}, "miss_cache": {}})
        for rule in rules:
            if not rule.get("enabled", True):
                continue
            try:
                sync_one_playlist(rule, ncm, lx, state, dry_run)
                time.sleep(0.25)
            except Exception as e:
                print(f"    ❌ 规则「{rule.get('name')}」同步出错：{e}")

        if not dry_run:
            atomic_write_json(STATE_PATH, state)
    finally:
        release_lock()


if __name__ == "__main__":
    main()