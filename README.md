# 本地课堂播放器（Lecture VOD 换源）

把自己有权访问的大学在线课堂点播（SJTU「好大学在线 / 科达 Keda」平台）镜像到一台自己的服务器上，
用一个**极简播放器**来看：拖动几乎即时、教师画面与课件画面同屏、进度跨设备、全程可自诊断。

> 只含代码，不含任何视频、字幕、课件或平台前端资源。凭据必须自己提供，登录与下载是你自己的账号行为。
> 仅供个人学习使用，请遵守所在学校的使用条款。

## 新手先看这个

整套东西只有两个前提：**你自己的账号能看这些课**，以及**把浏览器里的两层凭据导出来**。

| 层 | 是什么 | 存哪 | 有效期 |
|---|---|---|---|
| L1 OC 会话 | `_normandy_session`（课程平台 Cookie） | `credentials/normandy.txt` | 几天～几周，用来换票 |
| L2 播放器票 | `..._STORAGE_KEY_JWT_TOKEN`（内含 `accessToken`） | `<课程>/scripts/jwt.txt` | 约 2 小时，用来调接口 |

**上手五步**（每步都能单独验证，卡住就知道卡在哪）：

```bash
# 1. 体检：两层凭据在不在、过期没
python3 scripts/token_status.py

# 2. 拿 L1 换 L2（L1 失效会明确告诉你 HTTP 302）
python3 scripts/mint_vod_token.py

# 3. 看看远端比本地多了什么（不下载）
python3 scripts/update_all.py --dry-run

# 4. 下载并补 PPT 节点
python3 scripts/update_all.py

# 5. 起服务，浏览器开 127.0.0.1:18080
backend/vodctl.py start
```

取 Cookie 的每一步（DevTools 点哪里、复制哪一段、怎么检查贴错）都在
**[docs/凭据与Cookie指南.md](docs/凭据与Cookie指南.md)**。

## 为什么需要它

官方播放器的问题不是「服务器慢」，而是链路上每一跳都在限制你：

| 环节 | 官方表现 | 本地镜像后 |
|---|---|---|
| 拖动进度 | 重新协商、等 CDN 回源，常见 10–30 s | Range/206 + `posix_fadvise` 预读，通常 <200 ms |
| 双画面 | 强制合成或不可选 | 教师 / 课件两路独立，可自由切换、小窗拖动 |
| 倍速 | 受限于单条流 | 想开几倍开几倍（带宽允许的话） |
| 进度 | 绑在浏览器 local storage | 服务端落盘，换设备接着看 |
| 排障 | 只能猜 | 每次传输、每次卡顿、首帧耗时都有日志 |

## 长什么样

> 本仓库**不含任何截图**。界面描述：左边大画面是教师视频，右上可拖拽的小窗是**课件图片**
> （这一路不发视频流，按时间轴换图），底部 `PPT 跳转` 是平台抽出的幻灯片节点（点一下跳到那一页），
> 右侧是节次列表与逐句字幕。

## 结构

```
[浏览器]
   │  SSH 隧道：-L 18080:127.0.0.1:18080   -L 18766:127.0.0.1:18766
   ▼
服务器
├─ 18080  backend/server.py            主服务（v1.9）
│    /                   极简播放器（frontend/index.html，单文件无构建）
│    /speedtest          独立 SSH 隧道测速与健康检查页（frontend/speedtest.html）
│    /bookmarks          课程时间戳收藏夹总览页（frontend/bookmarks.html）
│    /api/*              目录 / 测速 / 健康 / 进度 / 收藏 / 裁剪排版 / 卡顿 / 版本
│    /media/*            视频流（防队头阻塞有界 206 + fadvise 预读）
│    /jy-application-resourcemanage*   平台 SPA 的适配层（把平台接口映射到本地文件）
└─ 18766  frontend/original-vod-prototype/server.py   薄宿主
     静态托管平台原版 SPA；其余请求反代回 18080（支持 VOD_PORT / VOD_FRONT_PORT）
```

- 两服务都只用标准库：`http.server` + `ThreadingMixIn`，Python 3.6+ 即可跑，无第三方依赖。
- 只监听 `127.0.0.1`：**安全边界是 SSH 隧道本身**，不要把 `HOST` 改成 `0.0.0.0`。

## 目录

```
backend/    server.py（主服务）、vodctl.py（启停）、fix_progress.py（进度修复）、
            run.sh / start-all.sh（薄包装）、fetch_nodes.py（抓 PPT 节点）
frontend/   index.html（播放器单文件）、speedtest.html（独立测速页）、
            bookmarks.html（课程收藏总览页）、original-vod-prototype/（SPA 薄宿主）
scripts/    update_all.py（增量下载）、mint_vod_token.py（换 token）、ppt_to_pdf.py（课件→PDF）
docs/       VOD后端技术文档.md、VOD前端技术文档.md、architecture-legacy.md（早期设计笔记）
examples/   manifest.example.json（数据契约示例）
```

## 快速开始

1. **拿到凭据**（你自己的账号）：平台 token 与会话 cookie 放在本机，路径见脚本头部说明；
   `scripts/mint_vod_token.py` 用于 token 过期后重铸。这些文件都在 `.gitignore` 里。
2. **下载媒体**：`python3 scripts/update_all.py`（增量、断点续传；按课程目录组织）。
3. **配目录**：把 `backend/catalog.example.json` 复制成 `backend/catalog.json`，
   填上 `teclId / name / dir`。目录结构：
   ```
   ~/vod-research/<dir>/videos/<label>_<channel>.mp4
   ~/vod-research/<dir>/subtitles/<label>.srt|.nodes.json
   ~/vod-research/<dir>/manifest.json
   ```
4. **跑起来**：
   ```bash
   ./backend/run.sh              # 18080 + 18766 一起
   ./backend/run.sh 18080        # 只重启主服务
   python3 backend/vodctl.py status
   ```
   本机开 `http://127.0.0.1:18080/`；远程用 SSH 隧道。

## 接口一览

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/version` | 版本 / pid / 写超时 / 分片上限（判断跑的是不是磁盘上的代码） |
| GET | `/api/ping` | 低延迟探活与 RTT / 活跃连接数 |
| GET | `/api/speedtest?mb=8` | 不可压缩内存流（绕开 SSH `-C` 压缩，实测客户端真实吞吐） |
| GET | `/api/health` | 实时活跃视频流速率、MP4 `moov` 位置、1× 平均码率与卡顿计数 |
| GET | `/api/courses` | 课程目录（复用 manifest 缓存） |
| GET | `/api/course/<teclId>` | 单课 manifest（节次、通道、码率） |
| GET | `/api/transcripts/<teclId>.zip` | 打包下载整门课全部转录（`txt/`、`srt/`、合并 `all_transcripts.txt`、可选 `nodes/` 与 `INDEX.txt`） |
| GET | `/media/<teclId>/<kind>/<file>` | 媒体流，支持 `Range`（开放区间有界 206 + `128 KB` 写块防队头阻塞） |
| GET | `/api/warm/<teclId>/<file>` | 手动把整文件读进 page cache |
| GET | `/api/stats` | 速率 / 流量 / seek / abort / 预热数 |
| GET/POST | `/api/progress` | 跨设备进度（落盘，带 `ts` 防乱序） |
| GET/POST/DELETE | `/api/bookmarks` | 跨节次时间戳收藏（含备注、自动抓取的字幕原文与 PPT 节点，落盘 `bookmarks.json`） |
| GET/POST | `/api/prefs` | 按课程记忆摄像头核心区域裁剪与双窗口自由排版（落盘 `prefs.json`） |
| POST | `/api/telemetry` | 播放器诊断：`waiting/stalled`、首帧 `timing` |
| GET | `/api/stutter` | 卡顿汇总（客户端 A + 服务端 B 推断） |

`/api/history` 仍返回，但**已废弃**：它是「Range 字节数 ÷ 文件大小 × 时长」猜出来的位置，
浏览器习惯性先取文件尾，所以数值天然偏大，不要拿来做续播。

## 运维

```bash
python3 backend/vodctl.py status|start|stop|restart|ensure [18080|18766|all]
```

- 按进程 cwd 认领实例，两个服务同名 `server.py` 也能分开重启；
- `ensure` 幂等，适合挂 cron 自愈：`*/5 * * * * .../backend/start-all.sh`；
- 日志：`/tmp/huanyuan.log`（18080）、`/tmp/keda18766.log`（18766）、
  `backend/playback.jsonl`（结构化诊断，10 MB × 5 轮转）。

## 课件通道：图片代替视频（省一半带宽）

真 PPT 是静态的。课件通道（1 Mbps 的屏幕录制）完全可以换成「按时间轴换一张 JPG」：

```bash
# 每节导出课件页图片（有平台时间点时 9 s/节，没有时约 85 s/节）
python3 scripts/ppt_to_pdf.py <课程目录> <课件视频> --emit-images <课程目录>/slides/<label>
```

后端多两条路由：`GET /api/slides/<teclId>/<label>`（页索引）与
`GET /media/<teclId>/slides/<label>/NNN.jpg`（单页图片）。
播放器选节时先取索引：命中就把小画面换成 `<img>`，**这一路视频流直接不发**，
滚到哪张图就取哪张（提前预取下一张）；没命中就照旧走视频。

实测（一节 60 min 的课）：课件图片 25–28 页共 **2.9–3.2 MB**，而课件视频是 **398 MB / 1 Mbps 持续**。
同一次播放服务端日志里只剩 `teacher1.mp4` 一路传输。

## 只要课件（不下载教师视频）

课件通道通常占一半体积，而且真正想留的是幻灯片。两条路：

```bash
# 路线 A：只下载"课件"这一路通道（教师画面跳过，体积约省一半）
python3 scripts/update_all.py --channels ppt

# 然后把它压成图片 / PDF
python3 scripts/emit_all_slides.py --course blockchain-apps
python3 scripts/ppt_to_pdf.py blockchain-apps wk06_20261010_id<sid>_ppt.mp4 \
        --from-nodes blockchain-apps/subtitles/wk06_20261010_id<sid>.nodes.json
```

```bash
# 路线 B：连视频都不下，只要 PDF → 先只拉节点（几 MB），再出图
python3 backend/fetch_nodes.py                 # 拉每节的幻灯片时间点 + OCR 文本
python3 scripts/ppt_to_pdf.py blockchain-apps wk06_20261010_id<sid>_ppt.mp4 \
        --from-nodes blockchain-apps/subtitles/wk06_20261010_id<sid>.nodes.json \
        --dry-run                              # 先看要出几页
```

`--channels` 收逗号分隔的通道名（`ppt`、`teacher1`…），只影响**下载**，manifest 里的其它通道照旧登记。

## 课件视频 → PDF

`scripts/ppt_to_pdf.py` 把一堂课的课件通道压成一份 PDF（一页一张幻灯片）：

```bash
# ① 有平台页数据（nodes.json）时：直接用它的时间点，不解码视频，一节课十几秒
python3 scripts/ppt_to_pdf.py <课程目录> <课件视频文件> \
        --from-nodes <课程目录>/subtitles/<label>.nodes.json -o 第06周.pdf

# ② 没有平台数据时：靠缩略图差分自己切页（一支 60 min 课件约 85 s）
python3 scripts/ppt_to_pdf.py <课程目录> <课件视频文件> -o 第03周.pdf --dry-run
python3 scripts/ppt_to_pdf.py <课程目录> <课件视频文件> -o 第03周.pdf
```

实测（同一门课）：
- `--from-nodes`：43 页，**14 s**；
- 自研切页：默认阈值 25 页 / 85 s；`--dedup 0` 保留每一次变化（≈49 页），接近平台给的 43 页；
- 平台自己的 43 个时间点里有 13 处间隔 < 8 s（幻灯片动画被当成新页），所以「一页一张」和「一次变化一张」是两种需求，用 `--dedup` 调。

做法：先把视频缩成 64×48 灰度缩略图取帧间差 → 差异超阈值就切页 → 取「动画播完」的稳定帧 →
跨页去重（翻回上一页的不重复出图）→ 按时间点从 1080p 原片提一张 JPEG → 用纯标准库写 PDF
（JPEG 直接以 `DCTDecode` 嵌入，不二次编码）。

实测：47 分钟 / 398 MB 的课件视频，1 fps 采样，解码约 2 分钟，出 PDF 与平台 AI 抽取的 35 页基本对齐。
依赖：`ffmpeg`（可用静态版）与 `numpy`；不需要 PIL / reportlab。

已知边界：视频里叠了教师画面的通道不适合（小图差异被人物动作放大，切页虚高）；
鼠标划动、滚动动画可能切出多余页，去重能吃掉大部分。

## 实测数据（8 门课 / 205 节 / 410 个通道文件 / 263 GB）

| 指标 | 数值 |
|---|---|
| 本机回环吞吐 | 283 MB/s |
| 教师通道码率 | 中位 ≈ 2.0 Mbps（841 MB / 3306 s） |
| 课件通道码率 | 中位 ≈ 1.0 Mbps（433 MB / 3306 s） |
| SSH 隧道有效吞吐（41 个传输窗口样本） | p10 147 KB/s ・ p50 731 KB/s ・ p90 2.0 MB/s |
| 首帧（选节 → 可播，25 次真实使用） | p50 989 ms ・ p90 5.3 s ・ max 14.1 s |

**结论**：瓶颈只在隧道，不在服务端。双通道 1× 播放就需要 ≈ 385 KB/s，而隧道中位只有 731 KB/s；
开到 2× 以上就必然追不上——日志里出现的 2×–12× 倍速，是「还会卡」的第一原因。

## 2026-12 实用增强

1. **防 SSH 单隧道队头阻塞 + 下载自动 `faststart`**：
   - `scripts/update_all.py` 下载完成自动校验 `moov` 原子位置，若在尾部则无损 `ffmpeg -c copy -movflags +faststart` 前置后再原子发布；
   - `backend/server.py` v1.9 将开放式 `Range: bytes=start-` 封顶为有界 206 分片（`moov` 在尾时首包 `512 KB`，中段跳跃 `2 MB`），`128 KB` 小块写入 + `TCP_NODELAY` + `256 KB` 回环缓冲，大幅减轻快跳/切节残留流对 SSH 隧道的堵塞。
2. **客户端真实测速 & 卡顿自检 / 无刷新原位重连**：
   - 播放器状态栏自带 **`测速` / `自检`** 与独立测速页 **`/speedtest`**，支持跳过前 1 MB 预热段测量真实稳态带宽并给出建议倍速；
   - 播放卡顿 `>2.5 s` 自动弹出分级诊断（区分 SSH 隧道断开、带宽不足当前倍速、连接假死），支持**每 2 秒自动探活恢复**及控制栏常驻 **`↻ 重连`**（快捷键 **`R`**），断网/换网后无需刷新整页即可恢复音视频与声音。
3. **时间戳收藏 & 课程收藏总览页（`/bookmarks`）**：
   - 播放控制栏 **`☆ 收藏`**（快捷键 **`B`**）一键收藏当前秒数并自动抓取当时字幕原文与 PPT 节点，进度条显示金色刻度点，右侧面板可切换「观看历史 / 本节收藏」；
   - 访问 **`/bookmarks`** 可按课程/节次浏览全部收藏、搜索备注与字幕、行内编辑、点击时间戳直达续播，并一键导出 Markdown 复习提纲。
4. **按课程记忆的摄像头裁剪 & 双窗口自由排版**：
   - 控制栏 **`✂ 裁剪`** 可在完整原始画面上框选更小核心矩形并等比例放回原位，按 `(课程, 通道)` 自动记忆；
   - **`⊞ 排版`** 支持画中画 / 左右并排 / 主左辅右 / 上下分屏预设及两个视频窗口自由拖动、四边/边角缩放与边缘吸附，按课程持久化到 `backend/prefs.json`。
5. **空白处全局倍速快捷键（无悬浮按钮）**：
   - 在页面非输入区域按 **`=` / `+`** 加速、**`-`** 减速（覆盖 `0.1×`–`12×` 共 18 档），倍速跨节次、跨课程与刷新自动保持。
6. **折叠式课程转录一键打包下载**：
   - 右侧课程卡片底部默认折叠的 **`▸ 打包下载本课转录`** 可展开并一键导出当前课程全部已转录内容为 `.zip`（支持自由勾选 `TXT` 纯文本 + 合并版 `all_transcripts.txt`、`SRT` 原始字幕与 `PPT` OCR 节点）。

## 已知限制

1. 平台 SPA 的前端资源不随仓库分发（版权与体积），需要你自己从浏览器里取，放到
   `frontend/original-vod-prototype/static/`；不放也能用极简播放器。
2. 进度、收藏与裁剪排版以单用户本地落盘为主，多台设备同时写同一节进度时以最新时间戳为准。
3. 平台原版 SPA 适配层只覆盖常用播放接口；时间戳收藏、裁剪、测速等功能主要在极简播放器（`18080`）提供。

## 文档

- [**凭据与 Cookie 指南**](docs/凭据与Cookie指南.md)：两层凭据从哪取、贴到哪、过期了怎么续（新手先看这个）
- [后端技术文档](docs/VOD后端技术文档.md)：路由、媒体服务、进度、日志、参数表、排障
- [前端技术文档](docs/VOD前端技术文档.md)：双播放器模型、错峰与预热、埋点、交互事件表
- [早期架构笔记](docs/architecture-legacy.md)

## 合法使用

- 只处理**你自己账号有权访问**的课程；凭据（`normandy.txt` / `jwt.txt`）等同密码，不要分享、不要提交。
- 采集到的视频、字幕、课件属于课程与讲者，**只限个人离线观看**，不要二次分发。
- 本仓库不含任何视频、字幕、课件或平台前端资源；若平台方或学校对本项目有异议，会立即下架。
- 请遵守所在学校的网络与信息使用规定。

## License

MIT。不含任何第三方视频内容与平台资源。
