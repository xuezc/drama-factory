# 多机位 + 动作中途衔接版本

基于 Drama Factory 主框架的完整能力增强，新增**分镜内多机位**与**长动作跨分镜中途衔接**能力（已并入本仓库）。

## 与主框架的差异

| 能力 | 主框架 | 本增强 |
|---|---|---|
| 分镜关键帧 | 单主机位 | 主机位 + `--cameras N` 多机位候选（存 `{sb_id}_cam{angle}.jpg`） |
| 跨分镜衔接 | 仅文本层承接描述 | **帧级衔接**：上一分镜视频末帧 → 下一分镜 first_frame（双图 keyframe 模式）+ 文本层中途状态描述双保险 |
| 提示词清洗 | 顿号多事件压缩为前两个（破坏动作中途状态） | 有机位/承接注入时保留完整动作描述 |

## 核心机制

1. **动作组（action_group）**：storyboard 记录字段。同一连续动作（如喝水跨两个分镜）的相邻分镜标相同动作组名——可经 `add_flowData_storyboard({ ..., actionGroup: "喝水动作" })` 写入，或直接编辑 `projects/{pid}/storyboard/storyboard.json`（内容数据已改为项目文件存储，见 README.md 存储架构）。
2. **链式视频生成**：video 阶段检测到分镜有前置动作组镜头且其末帧存在时，参考图组装为 `[前置末帧(→first_frame), 本分镜关键帧(→last_frame)]`，命中 agnes-video-2.5-flash 双图 keyframe 模式，画面从上一镜头动作中途状态无缝续接。
3. **末帧抽取**：每个动作组分镜视频生成成功后立即 FFmpeg 抽末帧缓存到 `projects/{pid}/end_frames/sb_{id}.jpg`；已生成但末帧缺失的会在幂等预检时自动补抽。
4. **场分组（scene_id）**：新增列，未回填时由 track 自动兜底（get_scene_storyboards）。
5. **编排顺序**：串行模式按 `(action_group, id)` 排序，同链严格串行；并发模式（`--concurrency >1`）下无组分镜与各动作链整体并行、链内仍串行。

## 用法

```bash
# 常规全流程（默认链式衔接开启，单机位，与原框架成本相同）
python scripts/pipeline_master_run.py

# 每分镜 3 机位候选（额外 2 张机位图成本）
python scripts/pipeline_master_run.py --cameras 3

# 关闭动作链衔接（退化为原框架行为）
python scripts/pipeline_master_run.py --no-chain

# 跨动作链并发视频生成
python scripts/pipeline_master_run.py --concurrency 3

# 指定分镜标注动作组后，只重跑链式视频
python scripts/pipeline_master_run.py --stage video
```

## 新增/改动文件

- `drama_factory/workspace.py`：storyboard 新列自动迁移（scene_id/action_group/end_frame_path/camera_angle）、场解析与动作组前后继查询、`add_flowData_storyboard` 支持 `actionGroup`/`sceneId` 参数
- `drama_factory/media.py`：`CAMERA_ANGLES` 六机位库、多机位关键帧生成、`extract_end_frame`（末帧/指定秒中途帧）、`generate_continuation_video`（双图链式）、`_collect_video_refs` 链式优先
- `scripts/pipeline_master_run.py`：storyboard 多机位阶段、video 链式编排（同链串行跨链并发）、`--cameras`/`--chain` CLI
- `prompts/modelPrompt/validate_image_prompt.md`：`storyboard_multicam` 类型
- `prompts/modelPrompt/validate_video_prompt.md`：动作链衔接校验维度
- `prompts/skills/production_execution_storyboard_panel.md`：动作组标注规则

## 已验证

- 编译全通过；数据库迁移幂等；项目 2 场解析 27 镜 6 组正确
- 集成干跑（伪造客户端）：链式双图参考组装、链式视频落盘入库、无末帧退化、真实视频抽末帧全通过
- 多机位与链式衔接为增量能力，不影响主框架既有行为

## 注意

- 同动作组某分镜重做时，其下游分镜需级联重做（删下游 manifest 条目与 end_frame 后重跑 video 阶段）
- 机位候选文件不占主 `image_path` 位，择优后可手动替换主关键帧
