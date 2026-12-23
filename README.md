# Drama Factory · 漫剧工业化生产管线

> 💡 **全流程免费**：只需注册一个 Agnes 免费账号（免费额度），即可从剧本包一路跑通到带字幕成片，全程零成本。
> 📌 **当前仅支持接入 Agnes**（文本/生图/生视频一体）；其他渠道接口已预留、尚未启用。

<p align="center">
  <img src="docs/screenshots/dashboard_overview.png" alt="Drama Factory 导演台总览：七阶段进度、实时质检、分镜网格" width="880"/>
</p>

基于 LLM + 生图/生视频 API 的 **2D 动漫条漫短剧全流程自动生产系统**：从一份剧本包出发，
自动完成角色资产、白模预演、分镜关键帧、视频提示词、多 Key 生视频、无损拼接、字幕烧录与语音质检，
最终交付竖屏/横屏完整成片。

<p align="center">
  <img src="docs/screenshots/dashboard_assets.png" alt="资产设定页：角色 Master 参考卡与场景卡" width="430"/>
  &nbsp;&nbsp;
  <img src="docs/screenshots/dashboard_storyboard_detail.png" alt="分镜详情：关键帧大图与六段式视频提示词编辑" width="430"/>
</p>

> 🖼️ 截图为可视化导演台（`dashboard/`）实时画面，演示项目来自内置
> [`script_packs/示例剧本包.json`](script_packs/示例剧本包.json)，画面由 Agnes 按剧本与角色参考图生成。

> 灵感与能力对标：可灵 Kling 的结构化分镜表、AniShort 的垫图闭环、LibTV 式「零成本试错层」
> （白模预演不消耗生图额度）。设计细节见 [README_director.md](README_director.md)。

---

## ✨ 核心特性

- **导演台白模预演**：先把人物站位/姿势/走位/机位结构化为 layout JSON，用 PIL 程序化渲染成黑白
  火柴人线稿，作为关键帧生成的 **0 号位垫图**，强制锚定人数、站位、比例与视角，零生图成本试错。
- **多 Key 轮转控频**：针对免费额度限流（429/503）的四级控频栈——秒级熔断换 Key、按 Key 独立
  防抖、全池冷却时按最早解冻时间动态唤醒、外层 bash 守望循环断点重启。
- **质量门禁 fail-closed**：关键帧逐帧人数/一致性多模态审查（意见回注重试）、视频落盘前三帧
  风格守卫、渲染完整性硬门禁（缺镜拦截）、字幕不基于旧成片烧录。
- **纯文件制数据层**：全部项目状态以 JSON 落盘于 `projects/{pid}/`，天然断点续跑、可手工兜底
  编辑、无数据库损坏风险；写盘采用临时文件 + 原子替换。
- **多渠道生图抽象（当前仅接入 Agnes）**：gptimg（gpt-image-2）/ aixoras（doubao-seedream-4.0）适配代码已预留（同调用签名、Key 分离），后续接入无需改管线。
- **链式动作衔接**：同 action_group 的下一分镜自动以上一分镜末帧作首帧，画面无缝续接。
- **Whisper 语音 QC**：全片逐镜语音识别与剧本对白对账，字符覆盖率不达标自动重生成。

### 🎬 白模预演（previz）示例

一次 `DirectorConsole.render()` 产出两版：**clean 纯线稿**（0 号位垫图，无任何文字标注，
防止标注泄漏进成片）与 **preview 标注版**（机位卡 / 姿势情绪 / 走位箭头 / 俯视走位图小窗，
供导演精修）：

<p align="center">
  <img src="docs/screenshots/director_clean.jpg" alt="白模 clean 纯线稿（0 号位垫图）" width="300"/>
  &nbsp;&nbsp;
  <img src="docs/screenshots/director_preview.jpg" alt="白模 preview 标注版：机位卡+姿势+走位箭头+俯视走位图" width="300"/>
  &nbsp;&nbsp;
  <img src="docs/screenshots/director_shot002_preview.jpg" alt="双角色对视白模：伸手喂猫" width="300"/>
</p>

走位动画 GIF：构图视图逐帧插值走位 + 右下角俯视小窗恒显完整路线 + 机位推拉视窗仿真
（[director_animatic.gif](docs/screenshots/director_animatic.gif)，点开查看动态效果）：

<p align="center">
  <img src="docs/screenshots/director_animatic.gif" alt="白模走位动画 GIF：走位插值 + 俯视路线小窗 + 推进运镜视窗" width="300"/>
</p>

> 上图对应示例剧本分镜 #1「深夜天台独坐」：wide 景别 + 推进运镜，小满 坐姿@矮墙，
> 水塔/多肉盆栽 白模道具，走位「走到矮墙坐下」。layout JSON 人可读可手编，
> 18 式姿势 × 8 向朝向 × 6 档景别 × 5 档机位角 × 9 档运镜 × 16 类道具白模，
> 详见 [README_director.md](README_director.md)。

## 🏗️ 整体架构

```
┌─────────────────────────────────────────────────────────────────┐
│  L5 交互层    dashboard/server.py (:8902) + index.html 轮询      │
├─────────────────────────────────────────────────────────────────┤
│  L4 编排层    pipeline_master_run.py（六阶段编排）                │
│               loop_driver.sh + rotate_video.py（守望式视频驱动）  │
│               pipeline_subagent_runner.py（子智能体并行执行）     │
├─────────────────────────────────────────────────────────────────┤
│  L3 领域层    drama_factory/：MediaPipeline（生产+QC 核心）           │
│               director_console + director_stickman（白模预演）    │
│               script_agent / production_agent / stage_subagents  │
│               memory / skills / llm（Agent 运行时基建）           │
├─────────────────────────────────────────────────────────────────┤
│  L2 网关层    AgnesClient = KeyPool + 控频 + chat/image/video    │
│               image_providers = 多渠道生图抽象                    │
├─────────────────────────────────────────────────────────────────┤
│  L1 数据层    projects/{pid}/ 纯 JSON（唯一事实源）               │
│               prompts/（提示词模板）skills/（生图渠道接入文档）    │
└─────────────────────────────────────────────────────────────────┘
```

### 数据流（项目目录布局）

```
script_packs/剧本包.json            # 输入：剧本 + 资产 + 分镜定义
        │  daily_new_project.py
        ▼
projects/{pid}/
├─ project.json                     # 项目元信息（画风/题材/画幅/模型）
├─ script/scripts.json              # 剧本
├─ assets/assets.json               # 角色（三视图+Master 图）与场景卡
├─ storyboard/storyboard.json       # 分镜定义 + 白模路径 + 机位卡
├─ video_prompts.json               # 六段式视频提示词（阶段 3 产物）
├─ video_manifest.json              # 已完成视频切片清单（阶段 4 产物）
├─ video/ · keyframe/               # 中间资产
├─ video_archive/ · keyframe_archive/  # 保底归档（重做前强制备份）
└─ {项目名}_完整成片[_字幕版].mp4     # 最终交付
```

## 🔄 六阶段流水线

| 阶段 | 命令 | 产物与门禁 |
|---|---|---|
| 0 建项目 | `scripts/daily_new_project.py 剧本包.json` | 剧本包 → 项目初始化 |
| 1 资产 | `pipeline_master_run.py --stage assets` | 角色三视图 → Master 单图派生 |
| 2 分镜 | `--stage storyboard --draft-mode auto` | 白模线稿垫图 → 关键帧 → 人数/一致性审查回注 |
| 3 提示词 | `--stage prompts` | 六段式校验 → `video_prompts.json` |
| 4 视频 | `--stage video` 或 `rotate_video.py` | 多 Key 轮转 i2v + 三帧风格守卫 |
| 5 拼接 | `--stage render` | 完整性硬门禁 → FFmpeg 无损串联 |
| 6 字幕 | `--stage subtitles` | Whisper 真实时间轴 → ASS 烧录字幕版 |
| 7 音频QC | `scripts/audio_qc_whisper.py` | 逐镜转写对账，覆盖率达标交付 |

六段式视频提示词结构：`References / 画面指令 / 按秒动作分解 / 台词与配音 / 镜头与运镜 / 负向约束与文字抑制`。

## 🚀 快速开始

### 1. 环境要求

- Python 3.10+（音视频依赖需要较新的预编译包）
- `pip install -r requirements.txt`（另需 `imageio-ffmpeg`：`pip install imageio-ffmpeg`）
- 可选：[whisper.cpp](https://github.com/ggml-org/whisper.cpp)（字幕烧录与语音 QC 需要，
  通过环境变量 `WHISPER_BIN` / `WHISPER_MODEL` 指定 whisper-cli 与 ggml 模型路径）
- 一个 **Agnes 免费账号**（免费额度即可跑通全部阶段；当前仅支持 Agnes，注册即用）

### 2. 配置

```bash
cp agnes.config.example.json agnes.config.json   # 填入 Agnes api_key；多把免费 key 填入 api_keys 数组
```

> 可选外部生图渠道（gptimg / aixoras）接口已预留但当前未启用：直接使用上一步的 Agnes 配置即可。

关键配置项（`agnes.config.json` 的 `drama_factory` 字段）：`art_style`（画风，对应
`prompts/skills/art_skills/` 目录名）、`story_style`、`video_ratio`（9:16 / 16:9）、
`image_model` / `video_model`、`video_mode`。

> 网络提示：若服务商需经代理访问，请 `export http_proxy=...` 并保持 `NO_PROXY` 为空
> （切勿设为 `*`，否则 DNS 劫持会导致 SSL 握手失败）。

### 3. 一条龙跑通示例项目

```bash
# 0) 用示例剧本包建项目（项目 ID 自动分配）
python scripts/daily_new_project.py script_packs/示例剧本包.json

# 1~3) 资产 → 白模预演+关键帧 → 视频提示词
python scripts/pipeline_master_run.py --project_id <ID> \
    --stage assets storyboard prompts \
    --draft-mode auto --review-rounds 2 --concurrency 2

# 4~6) 多 Key 轮转生视频 → 渲染拼接 → 字幕烧录（守望式，崩溃自动续跑）
nohup bash loop_driver.sh <ID> <总镜数> >> output_driver.log 2>&1 &

# 7) 语音质检
python scripts/audio_qc_whisper.py --project_id <ID>
```

也可一步跑全流程：`python scripts/pipeline_master_run.py --project_id <ID>`（默认全部阶段）。

### 4. 可视化导演台

```bash
python dashboard/server.py --port 8902 --host 127.0.0.1
# 浏览器打开 http://127.0.0.1:8902
```

支持项目浏览、全流程状态快照、实时日志、由剧本原文建项目、启动/终止管线、
分镜与提示词编辑、按 scope（keyframe/video/all）重做指定镜头。接口说明见
[dashboard/README_dashboard.md](dashboard/README_dashboard.md)。

## 🎛️ 多 Key 控频（视频阶段）

免费额度下生视频最易撞 429（额度耗尽）与 503（队列满），本项目采用四级控频栈：

```
loop_driver.sh          宏观守望：数盘上文件 → 调 worker → sleep 15 → 崩溃自动重启
└─ rotate_video.py      FastFailClient：429 零重试秒级熔断；5xx 短退避
   └─ KeyPool           429 的 key 冷却 120s；占用中的 key 不重复派发
      └─ 动态唤醒        全池冷却时按最早解冻时间休眠 min(wait, 5s) 后复查
```

补充节奏：提交后 25s 初始静默期（跳过前 30s 必然 in_progress 的无效轮询），随后 5s 高频
轮询捕获完成即下载；同 Key 连续提交防抖 3s，异 Key 零等待并发。

## 🛡️ 质量控制体系

**三层防线**：

1. **生成前锚定**：白模垫图 + Master Reference + 参考图组合（≤4 张）+ 六段式正向物理锚定词。
2. **生成中预算**：QC 重生成预算账本，防止无限重试烧额度。
3. **生成后守卫**：`check_video_style_guard` 抽首/中/末三帧检测末帧漂移、分身、画风、服装；
   关键帧层人数/一致性多模态审查未过带意见自动重试。

**实战排障心法**（来自大量生产复盘）：

- **场景圣经五层核对法**：跨镜物体漂移（如空调外机位置变来变去）时，按序检查
  资产卡 → 分镜 Prompt → 视频 Prompt → 白模线稿 → 空间几何逻辑 五层是否一致。
  参考卡是「内容复印机」：卡片自带多余背景杂物会被复印进每一帧。
- **i2v 首帧姿态放大陷阱**：提示词禁令压不过首帧参考。若关键帧姿态有歧义且 i2i 连续
  2~3 轮改不动，果断放弃 i2i，改用 t2i 全新构图 + 强正向物理锚定句
  （如「像钟摆一样垂挂，双脚正下方是空旷天空」），负面名词式禁令反而会引发反向联想。
- **定格补丁（Freeze-Frame Patch）**：末段 2 秒画风漂移而守卫漏检时，用 FFmpeg 冻结
  最后一个好帧补齐时长、音频流原样复制，确定性 100% 消除漂移、免于反复抽卡：
  ```bash
  ffmpeg -y -i input_drift.mp4 \
    -vf "trim=end=7.9,setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop_duration=2.3" \
    -t 10.125 -c:v libx264 -crf 18 -pix_fmt yuv420p -c:a copy output_fixed.mp4
  ```
- **保底成片优先纪律**：重做任何镜头前必须先归档旧版本到 `video_archive/` / `keyframe_archive/`，
  严禁未备份直接覆盖（管线与驱动均已内置此行为）。
- **僵尸进程防范**：重启驱动前按命令行查杀遗留进程，避免旧进程反复用旧任务回写
  `video_manifest.json`：
  ```powershell
  Get-CimInstance Win32_Process | Where-Object {
    ($_.Name -eq 'python.exe' -and $_.CommandLine -match 'rotate_video')
  } | Stop-Process -Force
  ```

## 🧪 测试

```bash
python tests/test_director_console.py   # 导演台白模渲染回归（不依赖网络）
python tests/smoke_test.py              # Mock 冒烟：Agent 循环/工具/工作区/记忆全链路
```

## 📁 目录结构

```
├─ scripts/                 # 管线入口与工具脚本
│  ├─ pipeline_master_run.py       # 六阶段总编排（主入口）
│  ├─ pipeline_subagent_runner.py  # 子智能体并行执行入口
│  ├─ daily_new_project.py         # 剧本包 → 项目初始化
│  ├─ gen_subtitles_drama_factory.py    # Whisper 时间轴 + ASS 字幕烧录
│  └─ audio_qc_whisper.py          # 逐镜语音 QC 对账
├─ drama_factory/           # 核心库（领域层 + 网关层 + 数据层）
├─ dashboard/               # 可视化导演台（HTTP 服务 + 前端）
├─ prompts/                 # 提示词模板（modelPrompt/ 与 skills/ 画风·题材卡）
├─ skills/                  # 多渠道生图接入文档
├─ script_packs/            # 剧本包（含示例剧本包.json）
├─ tests/                   # 回归与冒烟测试
├─ docs/screenshots/        # README 界面截图与白模预演示例
├─ rotate_video.py          # 通用视频阶段驱动（多 Key 轮转+渲染+字幕）
├─ loop_driver.sh           # 外层守望循环
└─ README_director.md       # 白模预演设计文档（深度）
```

## 📚 深入文档

- [README_director.md](README_director.md) —— 导演台白模预演设计：layout JSON、18 式姿势、
  机位卡、商业产品对标
- [README_multicam.md](README_multicam.md) —— 多机位 + 动作中途衔接设计
- [dashboard/README_dashboard.md](dashboard/README_dashboard.md) —— 导演台服务接口

## ⚠️ 已知限制

- 生图/生视频质量强依赖服务商模型能力，免费额度下 429/503 频繁，多 Key 池 + 低谷时段
  （如凌晨）效果最佳；
- `check_video_style_guard` 对「末段写实空镜」类漂移存在漏检盲区，交付前建议人工抽帧复核
  或使用定格补丁；
- 字幕烧录与语音 QC 依赖 whisper.cpp，需自行编译并配置环境变量；
- 画风样例卡（`prompts/skills/art_skills/*/images/`）由 AI 生成，仅供风格锚定。

## 📄 License

[MIT](LICENSE) —— 生成的短剧内容版权归使用者所有，请遵守目标平台的内容规范与当地法律法规。
