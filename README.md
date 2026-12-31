# MusicHub

![License](https://img.shields.io/badge/license-MIT-blue.svg)
![Python](https://img.shields.io/badge/python-3.11%2B-3776ab.svg)
![Status](https://img.shields.io/badge/status-v0.1.0-green.svg)

一个轻量的自托管歌单同步中枢，让 **LXServer（电脑 / 手机 / 平板 / TV / Web 播放器）** 与 **网易云音乐** 实现歌单双向同步、每日推荐自动拉取，并提供开箱即用的 Web 控制台。

> **当前版本说明（v0.1.0）**：Windows 原生环境（Python 3.13 + Node.js）已实测稳定运行；「歌单绑定向导」的保存写入及 docker-compose.yml 部署尚未完成完整端到端实测，欢迎试用并提 Issue 反馈！

## 核心特性

- **每日推荐自动拉取**：每天定时拉取 /recommend/songs，单向覆盖到指定歌单，错过时间开机自动补拉。
- **双向歌单同步**：基于 Base / LX / NCM 三方对比，两端新增与删除均自动同步（支持「我喜欢的音乐」及全部自建歌单）。
- **严格跨源匹配**：网易云源按 ID 精准同步；QQ / 酷我 / 酷狗等跨源歌曲采用「歌名相似度 + 精确歌手匹配 + 时长误差 ≤10s」三重校验，宁可跳过也不误配翻唱/搬运号，内置 7 天未匹配防限流缓存。
- **多重安全保护**：首次初始化只做并集不删歌；写入前自动备份；空歌单或单次删除超过 max(3, 25%) 自动触发熔断中止。
- **内置 Web 控制台（127.0.0.1:9528）**：支持 **网易云二维码扫码登录**、**歌单勾选绑定向导**、**内置定时调度器**、手动预览/同步、实时日志查看与连接测试。
- **适配器结构**：平台逻辑（`platforms/`）与目标播放器逻辑（`targets/`）解耦，方便后续扩展其他音乐平台或播放器。
- **音源局域网分发与智能无损排行（`/sources` + 9529）**：支持独立 .js 源统一管理、SHA256 去重、Token 只读分发，以及按个人听歌习惯与真实 `fLaC` 文件头校验的自动测速排序。

## 架构

``` text
洛雪桌面 / 手机 / 平板 / TV / Web 播放器
              ↕
      lxserver (Apache-2.0)
              ↕ HTTP API
      sync-hub (本项目，Web 控制台 + 内置调度器)
              ↕ HTTP API
    NeteaseCloudMusicApi (单独部署)
```

## 快速开始

### 方式一：Windows 免 Docker（已实测）

1. 提前安装 **Python 3.11+**（勾选 Add Python to PATH）与 **Node.js 20+**。
2. 分别部署并启动：
   - **LXServer**（[XCQ0607/lxserver](https://github.com/XCQ0607/lxserver)，默认端口 9527）
   - **NeteaseCloudMusicApi**（在独立目录执行 `npm init -y && npm install NeteaseCloudMusicApi@4.34.1`，建议仅监听 127.0.0.1:3000）
3. 登录 http://127.0.0.1:9527/admin 创建一个同步用户（**管理员与用户密码请仅使用英文和数字**）。
4. 双击本项目目录下的 **start.bat**，浏览器会自动打开 http://127.0.0.1:9528/。
5. 在控制台完成：填入 LXServer 连接信息 → **扫码登录网易云** → **歌单绑定向导**勾选歌单并保存 → 开始自动同步。

### 方式二：Docker Compose（实验性，欢迎反馈）

``` bash
touch config.yaml sync_state.json scheduler_state.json
docker compose up -d --build
```

启动后访问 http://127.0.0.1:9528/（远程主机请使用 SSH 端口转发或内网反代访问），按上述步骤完成扫码登录与歌单勾选即可。

## 可选：为 LXServer 开启在线设备实时广播

默认情况下，LXServer 的 HTTP 歌单写接口只更新服务端快照；在线客户端需重连后拉取。如需实时推送到所有在线设备，可运行可选补丁脚本并重新构建 LXServer：

``` bash
python patches/patch_lxserver_broadcast.py /path/to/lxserver/src/server/server.ts
cd /path/to/lxserver && npm run build
```

> 升级 LXServer 后如源码被覆盖，重新运行一次补丁脚本即可。

## 可选：Windows 后台无窗口自启（计划任务）

在 Windows 10/11 下，如果通过「任务计划程序」直接运行 `powershell.exe -WindowStyle Hidden -File run_*.ps1`，登录后仍可能弹出空的命令行黑框（尤其是默认终端设为 Windows Terminal 时）。

可使用仓库内置的通用静默启动器 `scripts/run_hidden.vbs`（通过 `wscript.exe` 以 `SW_HIDE` 启动，无弹窗、无闪框，并保留任务运行状态与退出码）：

- **程序或脚本**：`wscript.exe`
- **添加参数**：`//B //Nologo "C:\path\to\sync-hub\scripts\run_hidden.vbs" "C:\path\to\your\run_dashboard.ps1"`

```powershell
# 示例：通过 PowerShell 更新已有计划任务
$action = New-ScheduledTaskAction -Execute "wscript.exe" -Argument '//B //Nologo "C:\path\to\sync-hub\scripts\run_hidden.vbs" "C:\path\to\your\run_dashboard.ps1"'
$task = Get-ScheduledTask -TaskName "YourTaskName"
$task.Settings.Hidden = $true
Set-ScheduledTask -TaskName "YourTaskName" -Action $action -Settings $task.Settings
```

> `start.bat` 仍保留前台窗口，方便首次安装依赖与查看报错；如需静默常驻，请使用上述计划任务方式或 Docker。

## 可选：自定义音源分发与智能无损排行

如需要在电脑 / 手机 / 平板之间分发个人自定义音源，并优化 LXServer 的自动切源顺序，可访问 **`http://127.0.0.1:9528/sources`**：

- **本地管理（`127.0.0.1:9528/sources`）**：支持启用/禁用、排序、上传/删除、SHA256 哈希查重、Token 轮换、以及合并导出 `user_api.json`（兼容 `gz_` 压缩脚本）。
- **局域网只读分发（`0.0.0.0:9529`）**：强制 `?token=` 鉴权、无任何写接口，自动将含中文/特殊字符的文件名映射为纯 ASCII 短直链（`/raw/sXX_hash8.js`），避免安卓端 URL 导入编码异常；若存在统一转发壳源（`relay_source_path`），会硬性置顶 `#1` 并强制排除在 LXServer 解析池之外防止死循环。
- **三榜测速与每周自动体检（`source_ranker.py`）**：按 LXServer 歌单平台占比（红心歌单权重 ×3）加权抽样，对每个源进行单源隔离拨测（`enableAutoSwitchApiSource: false` + `excludeApiSources`），分别生成 **`flac` 无损榜**、**`flac24bit` Hi-Res 榜**、**`320k` 流畅榜**，并通过音频流前导字节校验真 `fLaC` 文件头与位深（防 MP3 假冒无损）；可一键同步重排 LXServer 与 9529 列表，也支持每周后台自动体检重排。
  - **防伪与对称采样规则**：已对齐 LXServer v2.2.2 响应字段（`type` / 顶层 `sourceId`/`sourceName` / `attempts[].status=="success"`）；新增原站域名一致性校验（`wy`/`tx`/`kw`/`kg`/`mg`），将跨平台代解析自动降为 `fallback` 兜底梯队而不封杀；启用多平台对称保底抽样防止主平台权重过高漏测其它平台；对 `tx`（QQ 音乐）样本校验官方 `real_media_mid`，拦截“同域名偷换错歌”（`wrong_mid` 每首扣 10 分）；`dead` 源 `native_pct` 显示为 `0.0%`。

~~~powershell
# Windows 专用网络放行 9529 只读分发端口（管理员 PowerShell）
New-NetFirewallRule -DisplayName "MusicHub Sources Dist (LAN)" -Direction Inbound -Protocol TCP -LocalPort 9529 -Profile Private -Action Allow

# 手动命令行测速并应用无损榜（可选）
python source_ranker.py --samples 8 --quality flac --apply
~~~
## 常见避坑

- **密码含中文报错**：LXServer 管理后台会将管理员密码写入请求头，含中文会触发 `non ISO-8859-1` 错误，请务必使用纯英文与数字。
- **自动更新覆盖歌单**：LXServer 自带的 `network_list_autocheck` 会用远程歌单覆盖本地列表，接管双向同步的歌单需清空 source / sourceListId（歌单向导已提供自动清除选项）。
- **跨源曲目安全保留**：网易云无正版版权或未通过严格校验的歌曲会保留在 LXServer 四端中，不会被删除。
- **手机端转发源与数量上限**：安卓端 `lx-music-mobile` 自定义源 `request()` 需传原始对象 `body: bodyObj`（传 `JSON.stringify` 会导致二次序列化报 400）；且官方手机版自定义源上限为 20 个，分发前需在 `/sources` 禁用多余条目。
- **重启 Dashboard 进程**：通过 `run_hidden.vbs` 启动的计划任务，`Stop-ScheduledTask` 不会结束后台 `python.exe` 子进程；修改后端代码后需先结束占用 9528 端口的 `python.exe` PID 再 `Start-ScheduledTask`。

## 隐私、安全与免责声明

- 本项目**仅用于个人歌单元数据备份与同步学习**，不存储、不分发、不提供任何音频文件及第三方音源脚本。
- 请遵守相关音乐平台的服务条款，自行承担使用非官方接口可能带来的账号风控或限制风险。
- **切勿**将 config.yaml、sync_state.json、scheduler_state.json、sources_state.json、source_scores.json、logs/ 或任何个人 Cookie、密码、.js 音源脚本提交到公开仓库（已内置 .gitignore）。

## 鸣谢与协议

- 上游生态：[XCQ0607/lxserver](https://github.com/XCQ0607/lxserver)（Apache-2.0）
- 网易云接口：NeteaseCloudMusicApi（Binaryify）
- 本项目基于 **MIT License** 开源。