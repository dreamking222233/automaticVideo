# 智能口播与故事表演视频自动剪辑系统 —— 项目交接与运维指南 (`HANDOFF.md`)

> **文档定位**：本文档面向接手本项目的开发者与 AI 助手，完整梳理系统当前架构、线上环境接入方式（含日志查询与测试视频拉取）、最新已上线的优化清单、已验证的性能与准确率基准、踩坑记录及后续改进方向。  
> **安全红线**：本文档**严禁包含任何真实 API Key、密码、COS 密钥或 SSH 私钥正文**；所有敏感凭据仅存放在各环境本地被 `.gitignore` 忽略的 `.env` 与 `密钥/mini.pem` 中。

---

## 一、项目概览与当前版本状态

- **GitHub 仓库**：`dreamking222233/automaticVideo`（默认主分支 `main`）
- **核心业务场景**：面向少儿主持、讲故事、评书表演课程的「**全班同稿协同批量自动剪辑**」Web 工作台。支持老师从手机或电脑批量导入同篇稿子的多条学生原片，可选上传「老师标准示范音视频」，由系统自动完成语音转写、文稿还原、AI 去留判断、全班+示范节奏基准算刀与成片渲染导出，并支持单条精修、逐刀试听对比与一键撤销。
- **当前线上最新代码基线**：`43d5d13`（及本交接文档提交），线上服务运行状态 `active`。

### 技术栈总览
| 层级 | 核心技术 / 服务 | 说明 |
| :--- | :--- | :--- |
| **前端** | Vue 3 + TypeScript + Vite + Naive UI | 桌面/移动端响应式 UI（针对 iPhone Safari / 微信内置浏览器与 iOS 相册保存深度适配） |
| **后端** | Python 3.12 + FastAPI + SQLite (`koubo.db`) | 多线程 I/O 池（转写/AI 并发） + 串行 `render_sem`（FFmpeg 成片渲染） + SSE 实时进度推送 |
| **语音转写 (ASR)** | 火山引擎·豆包录音文件识别 2.0 (`volc_asr.py`) | 字级时间戳 + 说话人分离（区分学生与画外老师） |
| **大模型推理 (LLM)** | **主用**：DeepSeek 官方直连 `deepseek-flash` (`reasoning_effort=high`)<br>**备用**：火山方舟 `doubao-seed-2-1-pro-260915` (`medium` 封顶) | 双平台自动容灾与 60s 熔断降级（`ark_llm.py`），支撑稿件还原与逐片段剪辑决策 |
| **音视频引擎** | FFmpeg (`libx264` + Hable HDR→SDR + PCM 拼接淡入淡出) | 帧级精确剪辑 + 16kHz 音频包络声响事件检测（`cutlist.py`） |
| **对象存储与加速** | 腾讯云 COS（Bucket：`automatic-video-1319076411`） + Nginx | 浏览器直传/直下 COS（4 域名全局分片调度）+ Nginx `/_internal_storage` 零拷贝加速 |

---

## 二、线上环境信息与日常运维（给接手 AI / 工程师的实操手册）

### 1. 环境基本信息
- **线上访问地址**：`https://video.xiaoleai.team/`
- **服务器公网 IP**：`43.164.133.153`（4 核 8G，Intel Xeon Platinum 8255C，Ubuntu 24.04）
- **SSH 登录方式**：
  ```bash
  # 私钥需放置于本地仓库 密钥/mini.pem（已加入 .gitignore，不入库）
  chmod 600 密钥/mini.pem
  ssh -i 密钥/mini.pem ubuntu@43.164.133.153
  ```
- **服务端关键路径**：
  - 代码根目录：`/opt/apps/automaticVideo`
  - Python 虚拟环境：`/opt/apps/automaticVideo/.venv/bin/python`
  - 环境配置文件：`/opt/apps/automaticVideo/.env`（不入库）
  - Systemd 服务单元：`automatic-video.service`
  - 数据根目录：`/opt/apps/automaticVideo/storage/`
    - SQLite 数据库：`storage/koubo.db`
    - 批次与视频目录：`storage/batches/<batch_id>/`
      - 批次级：`script.json`、`norms.json`、`margins.json`、`reference/`（`meta.json`、`profile.json`、`audio.wav`、`asr.json`、`source.*`）
      - 视频级：`<video_id>/`（`source.*`、`info.json`、`audio.wav`、`asr.json`、`decision.json`、`cutlist.json`、`rendered.json`、`output.mp4`、`preview.mp4`、`cos_meta.json`）

### 2. 环境变量说明（见 [.env.example](file:///Volumes/project/automaticVideo/.env.example) 与 [config.py](file:///Volumes/project/automaticVideo/backend/app/config.py)）
- `VOLC_SPEECH_API_KEY`：火山引擎豆包语音 2.0 Key。
- `DEEPSEEK_API_KEY`、`DEEPSEEK_MODEL=deepseek-flash`、`DEEPSEEK_BASE_URL=https://api.deepseek.com`：配置后**优先走 DeepSeek 官方直连**。
- `ARK_API_KEY`、`ARK_MODEL=deepseek-v4-1-flash-261017`、`ARK_REASONING_EFFORT=high`、`ARK_FALLBACK_MODEL=doubao-seed-2-1-pro-260915`、`ARK_BASE_URL`：火山方舟凭据与全局思考/降级参数。
- `ACCESS_PASSWORD`：网页访问密码。
- `COS_SECRET_ID`、`COS_SECRET_KEY`、`COS_REGION`、`COS_BUCKET`、`NGINX_ACCEL_PREFIX=/_internal_storage`：COS 与零拷贝加速配置。

### 3. 常用排查命令（查日志、查批次与用户手改反馈、拉取测试片）

> [!CAUTION]
> **重启线上服务前必须先检查是否有正在运行的批次！** `pipeline.py` 会在服务重启时将正在 `running` 的批次标为 `interrupted`。

```bash
# ① 重启前检查当前是否有正在处理的批次
ssh -i 密钥/mini.pem ubuntu@43.164.133.153 'cd /opt/apps/automaticVideo && .venv/bin/python -c "import sqlite3; c=sqlite3.connect(\"storage/koubo.db\"); print(c.execute(\"select id,name,status from batches where status='\''running'\''\").fetchall())"'

# ② 查看线上服务实时或指定时段日志（含接口请求、LLM 耗时与报错）
ssh -i 密钥/mini.pem ubuntu@43.164.133.153 'journalctl -u automatic-video.service --since "today" --no-pager | tail -n 120'
ssh -i 密钥/mini.pem ubuntu@43.164.133.153 'journalctl -u automatic-video.service --since "2 hours ago" --no-pager | grep -E "koubo\.|ERROR|WARNING|Traceback"'
```

```bash
# ③ 导出最近批次的 AI 剪辑决策 vs 老师手动修改点（edited / keep_pauses / keep_head / keep_tail）
# 这是分析「线上实际还存在哪些误剪或漏剪」最直接的数据来源：
ssh -i 密钥/mini.pem ubuntu@43.164.133.153 'cd /opt/apps/automaticVideo && .venv/bin/python -' << 'PYEOF'
from backend.app import pipeline, store
for b in store.list_batches()[:5]:
    print(f"=== {b['id']} | {b['name']} | {b['status']} | {b['message']} ===")
    for v in store.list_videos(b["id"]):
        doc = pipeline.load_decision_doc(v) if (store.video_dir(v) / "decision.json").exists() else {}
        ed = [d for d in doc.get("decisions", []) if d.get("edited")]
        print(f"  {v['id']} {v['filename']}: raw={v['raw_duration']}s out={v['out_duration']}s cuts={v['cuts']} keep_head={doc.get('keep_head')} keep_tail={doc.get('keep_tail')} keep_pauses={doc.get('keep_pauses')} edited={len(ed)}")
        for d in ed:
            print("    edited unit:", d)
PYEOF
```

```bash
# ④ 从线上或 COS 拉取测试原片 / 成片到 gitignored 的 数据/ 目录进行分析
ssh -i 密钥/mini.pem ubuntu@43.164.133.153 'ls -lh /opt/apps/automaticVideo/storage/batches/<batch_id>/<video_id>/'
scp -i 密钥/mini.pem ubuntu@43.164.133.153:/opt/apps/automaticVideo/storage/batches/<batch_id>/<video_id>/output.mp4 ./数据/
# 若原片本地缓存已清理但 COS 存在，可在服务器用 cos_store.pull_to_local(cos_key, dst) 拉取回本地后再 scp 下载
```

### 4. 标准部署上线流程
```bash
# 1. 若修改了前端代码，先在本地做类型检查与打包（frontend/dist/ 不入 git，需单独 rsync）
cd frontend && npx tsc --noEmit && npm run build && cd ..

# 2. 提交后端/前端源码到 GitHub
git push origin main

# 3. 同步前端产物到服务器（若改动了 frontend）
rsync -avz --delete -e "ssh -i 密钥/mini.pem" frontend/dist/ ubuntu@43.164.133.153:/opt/apps/automaticVideo/frontend/dist/

# 4. 服务器拉取最新代码并重启（先确认无 running 批次！）
ssh -i 密钥/mini.pem ubuntu@43.164.133.153 'cd /opt/apps/automaticVideo && git pull --ff-only origin main && sudo systemctl restart automatic-video.service && sudo systemctl is-active automatic-video.service'

# 5. 健康检查
curl -sf https://video.xiaoleai.team/api/auth/status
```

---

## 三、已完成的关键优化清单（最新 5 次迭代复盘）

按时间倒序汇总近期解决的线上真实痛点与实测验证数据：

1. **手机上传切屏断点续传 + 整批实时总剪辑进度百分比（`43d5d13`）**
   - **背景**：手机端多选上传或点击剪辑后，用户常切回微信或锁屏，且需要直观了解整批总剪辑百分比。
   - **改动**：
     - [api.ts](file:///Volumes/project/automaticVideo/frontend/src/api.ts)：增加页面可见性与联网监测（`waitUntilVisibleAndOnline`）；切屏/断网时暂缓发新分片，被系统挂起的分片不消耗正常重试次数，已传 COS 的分片 ETag 完整保留，回到前台自动续传；[BatchDetail.vue](file:///Volumes/project/automaticVideo/frontend/src/pages/BatchDetail.vue) 为失败上传行增加一键 **`重试`** 与 `beforeunload` 防误关提醒。（注：受限于 iOS Safari / 微信浏览器系统机制，选文件上传阶段仍建议保持前台，切走会暂停；点「开始剪辑」后则完全在云端后台跑。）
     - [pipeline.py](file:///Volumes/project/automaticVideo/backend/app/pipeline.py) (`compute_batch_progress`) 与 [main.py](file:///Volumes/project/automaticVideo/backend/app/main.py)：实现五阶段加权 `0% ~ 100%` 实时总进度（转写 `0→22%`、定稿 `22→30%`、并发 AI 决策 `30→65%` 每条完成即递增、算刀 `65→70%`、FFmpeg 渲染帧进度 `70→96%`、COS 同步 `97%`、完成 `100%`），在 [BatchDetail.vue](file:///Volumes/project/automaticVideo/frontend/src/pages/BatchDetail.vue)、[BatchList.vue](file:///Volumes/project/automaticVideo/frontend/src/pages/BatchList.vue) 与浏览器标题同步展示。

2. **修复「哪怕传了示范音频，评书/表演片头片尾还是被剪掉」的 Bug（`9120bd7`）**
   - **根因**：对线上 `12.29`（`380efebb`，9 条）和 `11月29日 13:38`（`554508ff`，6 条）排查发现，全部 15 条学生视频和 2 条示范视频开头/结尾都有响亮的**开场/收尾醒木（惊堂木「啪！」）**（峰值 `-7 dB ~ -17 dB`），但 `cutlist.py` 原来对首尾只往外扩 `0.32s / 0.42s` 且不做声响检测，`reference.py` 也只提取句间锚点、忽略了 `0 -> 首字` 与 `末字 -> 结尾`。导致 15/15 条视频开头被切掉 `1.26s ~ 3.14s`。
   - **修复**：
     - [cutlist.py](file:///Volumes/project/automaticVideo/backend/app/core/cutlist.py) 提取统一助手 `_edge_bounds`，对片头和片尾运行 `Energy.detect_events()`，向两侧自动扩出 `ACTION_HEAD_PAD=1.0s` / `ACTION_TAIL_PAD=0.65s` 抬手收势画面，距边界 `<= 0.85s / 0.60s` 且无废话时整段贴边不碎切（同时严格以已剪除老师口令 `prev_end + GUARD` 为安全边界，不误放废话）。
     - [reference.py](file:///Volumes/project/automaticVideo/backend/app/core/reference.py) 提取 `head_lead` / `head_has_event` / `tail_lead` / `tail_has_event`，[pipeline.py](file:///Volumes/project/automaticVideo/backend/app/pipeline.py) 算刀时同步传入；线上对上述 15 条真片实测复验，**片头完整保留率从 `0/15` 提升至 `15/15`，片尾保留 `15/15`**。

3. **主推理引擎切换为 DeepSeek 官方 `deepseek-flash (high)` 并建立双平台容灾（`1389ad1`）**
   - **真实批次对比实测**（拿线上 5 条视频共 `567` 个语音片段对比 `deepseek-flash (high)` vs `doubao-seed-2-1-pro-260915 (high)`）：
     - **准确率一致率**：`567 / 567`（**100.0% 完全零分歧**）。
     - **分析耗时**：整批稿件还原 `96.86s`（豆包 `high` 超过 `240s` 超时）；5 条并发 AI 判断 **`117.80s`**（`30.4s ~ 117.8s`），相比豆包历史 `471.5s` **提速约 4.0 倍**。
     - **费用**：5 条整批全部高思考总计 `23,563` 输入 / `99,089` 输出 tokens，折合 **闲时 ¥0.42 / 高峰 ¥0.83**（比豆包 `¥3.12+` 降低 `73% ~ 86%`）。
   - **架构细节**（[ark_llm.py](file:///Volumes/project/automaticVideo/backend/app/providers/ark_llm.py)）：当 `DEEPSEEK_API_KEY` 存在时默认走官方直连（自动启用 `json_object` + System Prompt Schema 约束，因官方对开启思考模型暂不支持 `json_schema`）；遇 `401/402/403/404` 立即触发 60 秒熔断并无缝切换至火山方舟 `doubao-seed-2-1-pro-260915`（并将备用思考等级封顶在 `medium` 防阻塞）。

4. **FFmpeg 成片渲染提速 49% + 体积缩小 33% & 移动端锁屏重连提示（`5b4d73c`）**
   - **FFmpeg 优化**（[render.py](file:///Volumes/project/automaticVideo/backend/app/core/render.py)、[pipeline.py](file:///Volumes/project/automaticVideo/backend/app/pipeline.py)）：
     - 输入端传入 `-threads 0 -to <最后保留区间末端 + 余量>`（跳过末尾被裁片段解码而不破坏第 `0` 帧编号），并配合 `-preset veryfast -crf 21 -x264-params subme=1:me=dia:ref=1:trellis=0:rc-lookahead=10`。线上 4 核 Xeon 实测提速约 `49%`（`46.8 fps -> 69.5 fps`）、成片体积减小约 `33%`（加快 iPhone 相册下载保存）；480p 网页预览改用 `-threads 2 -preset superfast -crf 28`。
   - **移动端唤醒同步**：[BatchDetail.vue](file:///Volumes/project/automaticVideo/frontend/src/pages/BatchDetail.vue)、[VideoReview.vue](file:///Volumes/project/automaticVideo/frontend/src/pages/VideoReview.vue)、[BatchList.vue](file:///Volumes/project/automaticVideo/frontend/src/pages/BatchList.vue) 均监听 `visibilitychange` / `pageshow` / `online` 与 `EventSource.onerror` 自动重连。

5. **道具声/吹气拟声保护、老师标准示范参考、单刀试听与一键撤销（`6750c20`）**
   - [cutlist.py](file:///Volumes/project/automaticVideo/backend/app/core/cutlist.py)：`Energy.detect_events()` 基于底噪 `+12 dB` 自适应阈值探测道具声/吹气/拍手，`plan_cuts` 仅裁切事件前后的纯静音；新增动作 cues 保护与 `keep_pauses` / `keep_head` / `keep_tail` 撤销状态。
   - [decide.py](file:///Volumes/project/automaticVideo/backend/app/core/decide.py) & [script_infer.py](file:///Volumes/project/automaticVideo/backend/app/core/script_infer.py)：明确少儿表演拟声词、吹气 `"呼"`、喷嚏蓄力、角色笑声/感叹词必须保留。
   - [reference.py](file:///Volumes/project/automaticVideo/backend/app/core/reference.py)：支持上传示范音频/视频（含 `.m4a` / `.caf` / `.mov` 等），作为标准稿和节奏/声响锚点基准。
   - [main.py](file:///Volumes/project/automaticVideo/backend/app/main.py) & [VideoReview.vue](file:///Volumes/project/automaticVideo/frontend/src/pages/VideoReview.vue)：放行同批其他视频导出期间对已完成视频的单条交互微调；提供全量刀口列表（含 `▶ 试听衔接`、`▶ 听被剪原片 ±0.6s 自动暂停`、`↩ 撤销此刀`、`恢复剪除`、`恢复 AI 默认`）。

---

## 四、核心代码目录速查

- **后端核心**：
  - [backend/app/config.py](file:///Volumes/project/automaticVideo/backend/app/config.py)：读取 `.env` 配置（DeepSeek / 方舟 / 豆包语音 / COS / 密码）。
  - [backend/app/main.py](file:///Volumes/project/automaticVideo/backend/app/main.py)：FastAPI 接口、SSE 事件流、COS 分片签名接口、完整刀口构建 `_build_blades`。
  - [backend/app/pipeline.py](file:///Volumes/project/automaticVideo/backend/app/pipeline.py)：五阶段批处理编排、单条精修重算 `apply_edit`、异步导出 `start_render`、实时总进度计算 `compute_batch_progress`。
  - [backend/app/core/cutlist.py](file:///Volumes/project/automaticVideo/backend/app/core/cutlist.py)：音频能量包络、非静音声响事件检测 `detect_events`、首尾保护 `_edge_bounds` 与 `plan_cuts`。
  - [backend/app/core/reference.py](file:///Volumes/project/automaticVideo/backend/app/core/reference.py)：示范音视频解析、首尾与句间声响锚点提取、与学生全班基准合并。
  - [backend/app/core/decide.py](file:///Volumes/project/automaticVideo/backend/app/core/decide.py) / [script_infer.py](file:///Volumes/project/automaticVideo/backend/app/core/script_infer.py) / [rhythm.py](file:///Volumes/project/automaticVideo/backend/app/core/rhythm.py) / [script_align.py](file:///Volumes/project/automaticVideo/backend/app/core/script_align.py)：大模型剪辑判断、文稿还原、全班节奏对比与逐字位置匹配。
  - [backend/app/core/render.py](file:///Volumes/project/automaticVideo/backend/app/core/render.py)：FFmpeg 帧级裁剪与 HDR→SDR Hable 色调映射渲染导出。
  - [backend/app/providers/ark_llm.py](file:///Volumes/project/automaticVideo/backend/app/providers/ark_llm.py)：DeepSeek 官方 + 火山方舟统一 LLM 客户端与容灾降级。
  - [backend/app/providers/volc_asr.py](file:///Volumes/project/automaticVideo/backend/app/providers/volc_asr.py) / [cos_store.py](file:///Volumes/project/automaticVideo/backend/app/providers/cos_store.py)：豆包 ASR 与腾讯云 COS 客户端。
- **前端核心**：
  - [frontend/src/api.ts](file:///Volumes/project/automaticVideo/frontend/src/api.ts)：API 封装与支持切屏暂停/续传的 COS 全局并发上传调度器。
  - [frontend/src/pages/BatchList.vue](file:///Volumes/project/automaticVideo/frontend/src/pages/BatchList.vue)：工作台首页（新建批次、示范选择、批次列表实时进度）。
  - [frontend/src/pages/BatchDetail.vue](file:///Volumes/project/automaticVideo/frontend/src/pages/BatchDetail.vue)：批次协同控制台（流水线、实时总进度条、锁屏提示、多轨刀口分布、全班朗读矩阵）。
  - [frontend/src/pages/VideoReview.vue](file:///Volumes/project/automaticVideo/frontend/src/pages/VideoReview.vue)：单条精修台（预览跳剪、双轨时间轴、刀口试听与一键撤销、底部导出悬浮条）。
  - [frontend/src/components/AlbumSaveModal.vue](file:///Volumes/project/automaticVideo/frontend/src/components/AlbumSaveModal.vue) / [frontend/src/mobile.ts](file:///Volumes/project/automaticVideo/frontend/src/mobile.ts)：iOS 系统相册保存弹窗与防息屏 WakeLock。

---

## 五、已踩过的坑与开发红线（接手前必读）

1. **FFmpeg 禁止事项**：
   - **禁止混用 `-c:v copy` 与 `libx264` 重编码拼片**：iPhone `.mov` 为变帧率（VFR）且用苹果硬件 VideoToolbox 编码，直拷段与 x264 段的 SPS/PPS（`avcC`）参数不一致，会导致 iOS 系统相册和微信无法播放。
   - **禁止将多个 `-ss` 作为独立输入塞进单一 `-filter_complex`**：在线上 4 核机器上实测反比单输入全解码更慢，且 `-preset superfast` 会关闭 MB-Tree 导致固定机位口播成片体积翻倍。
   - **必须保留完整 `TONEMAP`（Hable npl=200）**，否则 iPhone 杜比视界/HLG 原片导出会严重过曝泛白。
2. **DeepSeek 官方接口特性**：
   - 开启 `thinking` 时，DeepSeek 官方 `deepseek-flash` 目前对 `response_format: {"type": "json_schema"}` 返回 `400`，必须用 `json_object` + System Prompt 注入 Schema；`ark_llm.py` 已针对 `provider == "deepseek"` 直接默认走 `json_object`。
3. **无绿工作室视觉规范**：
   - 全站刻意遵循克制的苹果风无绿设计体系：主墨黑 `#18181b` / 深钛灰 `#27272a`、状态进行蓝 `#3b82f6`、警示琥珀 `#d97706`、切口红 `#e11d48`，不要引入刺眼的纯绿色块。
4. **前端构建产物同步**：
   - `frontend/dist/` 被 `.gitignore` 忽略，**每次改前端代码部署线上时，必须本地 `npm run build` 后手动 `rsync` 到服务器**，单靠服务器上 `git pull` 不会更新静态页面。

---

## 六、后续建议继续观察与优化的方向

1. **持续追踪线上老师 `edited=True` 微调样本**：定期运行上文「常用排查命令 ③」查看新批次的 `edited` 片段与 `keep_pauses`，若发现同一类口误、拟声词或角色台词被高频撤销，可定向补充到 `decide.py` 的系统提示词或 `cutlist.py` 的声学规则中。
2. **`script_infer`（还原标准稿）思考耗时权衡**：目前 `script_infer.py` 与 `reference.py` 也遵循 `ARK_REASONING_EFFORT=high`（5 人批次约 `97s`）；若老师以后单批上传 15～20 人以上，可考虑仅在还原标准稿步骤改为 `medium`（通常可降到 `20~40s`）而逐条精判保留 `high`。
3. **跨句连贯动作音识别**：若未来遇到学生在视频「正中间」做了长达 `> 2.6s` 的纯无声动作（无道具声音、无台词），目前规则会视作过长停顿而收紧；若示范里同一位置有大停顿，会靠 `reference` 锚点放行，无示范时如需要支持，可结合视觉光流/关键点变化辅助判断。
4. **手机相册与后台上传体验**：iOS H5 受系统沙盒限制无法突破「后台保活上传」；如未来高频遇到单批超 15 条超大体积视频上传场景，可考虑增加轻量「文件分片指纹本地记录」或评估微信小程序/原生壳方案。
