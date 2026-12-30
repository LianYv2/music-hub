"""
可选补丁：为 XCQ0607/lxserver (Apache-2.0) 的歌单 HTTP 写接口补上 WebSocket 实时广播。
用法：python patches/patch_lxserver_broadcast.py [lxserver/src/server/server.ts 路径]
打完补丁后需在 lxserver 目录重新执行 npm run build 并重启服务。
"""
import shutil
import sys
from pathlib import Path

default_path = Path(__file__).resolve().parent.parent.parent / "lxserver" / "src" / "server" / "server.ts"
p = Path(sys.argv[1]) if len(sys.argv) > 1 else default_path

if not p.exists():
    raise SystemExit(f"未找到文件：{p}\n请传入 lxserver 的 src/server/server.ts 路径。")

bak = p.with_name("server.ts.bak_synchub")
if not bak.exists():
    shutil.copy2(p, bak)
    print(f"已备份原文件 -> {bak}")

src = p.read_text("utf-8")
if "broadcastUserListOverwrite" in src:
    print("检测到已打过实时广播补丁，无需重复修改。")
    raise SystemExit(0)

anchor = "let wss: LX.SocketServer | null"
if src.count(anchor) != 1:
    raise SystemExit(f"未唯一找到锚点（可能 lxserver 版本已变动）：{anchor}")

helper = """let wss: LX.SocketServer | null

// [sync-hub patch] 将服务端最新歌单实时广播给指定用户的所有在线同步客户端
const broadcastUserListOverwrite = async (targetUser: string, snapshotKey: string) => {
  try {
    if (!wss) return
    const userSpace = getUserSpace(targetUser)
    const listData = await userSpace.listManage.getListData()
    const action = { action: 'list_data_overwrite', data: listData } as const
    const tasks: Array<Promise<void>> = []
    for (const client of [...(wss.clients as Set<any>)]) {
      if (client.userInfo?.name !== targetUser || !client.moduleReadys?.list) continue
      const pushTask = client.remoteQueueList.onListSyncAction(action).then(async () => {
        return userSpace.listManage.updateDeviceSnapshotKey(client.keyInfo.clientId, snapshotKey)
      })
      const timeoutTask = new Promise<void>((_, reject) =>
        setTimeout(() => reject(new Error('timeout')), 5000)
      )
      tasks.push(
        Promise.race([pushTask, timeoutTask]).catch((err: any) => {
          console.warn(`[sync-hub] 推送客户端失败 (${targetUser}/${client.keyInfo?.clientId}):`, err?.message || err)
        })
      )
    }
    if (tasks.length) await Promise.all(tasks)
    console.log(`[sync-hub] 实时广播完成: 用户=${targetUser}, 在线设备=${tasks.length}, snapshot=${snapshotKey}`)
  } catch (err: any) {
    console.error('[sync-hub] 实时广播异常:', err?.message || err)
  }
}"""
src = src.replace(anchor, helper, 1)

target_inc = "const newSnapshotKey = await userSpace.listManage.createSnapshot()"
if src.count(target_inc) != 3:
    raise SystemExit(f"增量快照点数量变化（预期 3，实际 {src.count(target_inc)}），已安全中止。")
src = src.replace(
    target_inc,
    target_inc + "\n            await broadcastUserListOverwrite(username, newSnapshotKey)",
)

target_full = "// Create a snapshot after update\n            await userSpace.listManage.createSnapshot()"
if src.count(target_full) != 1:
    raise SystemExit("未唯一找到全量覆盖快照点，已安全中止。")
src = src.replace(
    target_full,
    "// Create a snapshot after update\n            const newSnapshotKey = await userSpace.listManage.createSnapshot()\n            await broadcastUserListOverwrite(username!, newSnapshotKey)",
    1,
)

p.write_text(src, "utf-8")
print("✅ 广播补丁已写入！请在 lxserver 目录运行 npm run build 并重启 lxserver。")