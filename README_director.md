# 🎬 导演台（Director Console）—— 白模预演设计文档

在生成分镜关键帧**之前**，先把「人物站位 / 姿势 / 走位 / 机位 / 场景搭建」结构化为一份
**layout JSON**，由 PIL 程序化渲染成**白模预演图（previz）**，作为关键帧生成的 **0 号位参考图（垫图）**，
强制锚定最终画面的人数、站位、比例与视角。白模预演不消耗生图额度（LibTV 式「零成本试错层」），
成片画面「严格按参考图构图产出」（AniShort 式垫图闭环）。

## 一、商业产品对标（2026-09 调研）

| 产品 | 借鉴点 | 本导演台对应实现 |
|---|---|---|
| 可灵 Kling 3.0 Omni | 分镜表结构化：每镜可指定时长/景别/视角/运镜 | `camera` 机位卡（shot_size/angle/move/target） |
| Sora Storyboard | 分镜=数据卡片，改单卡不重生成整段 | layout JSON 按分镜落盘 `{sb_id}_director_layout.json` |
| 海螺 AI 导演模式 | 运镜做成勾选控件而非纯文本 | 前端运镜/景别下拉枚举（与 LLM 共用同一枚举表） |
| 即梦 / Vidu / Boords | @主体库引用、参考槽位 | `characters[].asset_id` 绑定项目角色资产 |
| Shot Designer / ShotPro | 俯视 blocking 图：机位图标+视锥、走位箭头、站位吸附 | 构图视图 + 俯视走位图双视图（PIL 与 SVG 双端同数学） |
| Storyboarder Shot Generator | 姿势库摆 pose（不做 3D IK） | 18 式 2D 姿势库 × 8 向朝向 × 身高/景深滑杆 |
| Runway Camera Control | 运镜有限参数化 | camera.move 九档（推拉摇移跟手持） |
| AniShort / LibTV（3D 导演台） | 白模先行 → 按参考图出片，抽卡率大降 | 白模 clean 图 0 号位垫图 + 白模防线提示词 |
| DramaBuddy（阅文） | AI 排分镜、导演人工精修「AI 起草、人修 Edge」 | `build_director_layout`（LLM）+ 导演台 UI 手动精修 |
| Krock.io | 白模 / 关键帧对照 | 底部 side-by-side 对比区 + 「以白模垫图重做关键帧」 |

## 二、数据模型（layout JSON v2）

存储：`projects/{pid}/assets/storyboard/{sb_id}_director_layout.json`（人可读可手编）。

```json
{
  "version": 2, "sb_id": 10,
  "camera": {"shot_size": "wide", "angle": "low", "move": "push",
              "target": "林晚", "pos": [0.5, 1.1], "facing": -90},
  "scene":  {"name": "地下车库", "horizon_y": 0.42,
              "props": [{"name": "奔驰车", "type": "car", "x": 0.72, "y": 0.62, "w": 1.1}]},
  "characters": [{"name": "林晚", "asset_id": 73, "x": 0.3, "y": 0.58,
                   "facing": 20, "pose": "pointing", "emotion": "愤怒", "h": 1.0}],
  "motions": [{"char": "林晚", "from": [0.3, 0.58], "to": [0.5, 0.6],
                "type": "walk", "label": "冲向奔驰车"}],
  "dialogue": "……谁把我的车封了？", "notes": "仰拍强化压迫感",
  "source": "llm|manual|default", "canvas": {"w": 1312, "h": 736}
}
```

坐标约定（前后端同一套数学）：
- `x` 0=画面左缘 → 1=右缘；`y` 是**景深**：0=画面深处（人小），1=紧贴镜头（人大）；
- `facing` 俯视角度：0=画面右，90=面向镜头，180=画面左，270=背对镜头（对话双方对视如 20°/200°）；
- 姿势关节以身高 H 为单位（y 向上、0=脚底；+x=面朝方向，渲染按 facing 镜像）；
- 画布尺寸跟随项目画幅（16:9→1312×736，9:16→736×1304，自动适配）。

枚举库（LLM 提示词、`/api/director/library`、前端编辑器三方共用，定义唯一在
`drama_factory/director_console.py`）：**18 式姿势库**（站立/行走/奔跑/坐姿/席地而坐/跪姿/跪地痛哭/
指向/呐喊/挥手/思考/抱臂/举手/蹲下/出拳/伸手/躺倒/摔倒）、**6 档景别**、**5 档机位角**、
**9 档运镜**、**7 类走位**、**16 类道具白模**（车/柱/门窗/桌椅/沙发/床/柜/楼梯/墙/屏……）。

## 三、渲染（drama_factory/director_console.py）

一次 `DirectorConsole.render()` 产出两版：

| 版本 | 文件 | 用途 |
|---|---|---|
| clean 纯线稿 | `{sb_id}_director_draft.jpg` | 关键帧生成 0 号位参考图（无文字/无箭头/无标注，防泄漏进成片） |
| preview 标注版 | `{sb_id}_director_preview.jpg` | 导演台 UI 与胶片条缩略图（信息栏/姿势标签/俯视走位图/台词） |

构图视图要素：地平线、道具块（接地阴影锁定空间）、白模假人（关节连线+面部朝向标记+
接地阴影+身高按景深透视）、过肩前景剪影、走位箭头（标注版）、信息栏（景别/机位/运镜/
人数/台词，标注版）。俯视走位图要素：网格地面、道具块、假人圆点+朝向扇叶、**机位图标+
FOV 视锥（视锥长度≈景别）**、走位箭头。

关键帧提示词同步注入「白模构图参考防线」：白模线稿仅锁构图，严禁把简笔风格/白底/箭头带入成片
（`media._clean_storyboard_prompt`，存在 `director_draft_path` 时自动启用）。

## 四、自动化

### 管线自动（scripts/pipeline_master_run.py）
阶段② 关键帧生成前自动执行「导演台阶段」：

```bash
python scripts/pipeline_master_run.py --project_id 9 --stage storyboard          # 默认 auto
python scripts/pipeline_master_run.py --draft-mode llm_image ...                 # 旧版 LLM 生图草图
python scripts/pipeline_master_run.py --draft-mode off ...                       # 跳过白模
```

`auto` 模式：主关键帧缺失且无白模的分镜 → `media.build_director_layout`（LLM 结构化排版，
JSON 校验 3 轮重试，人数硬约束对齐资产）→ `render_director_layout`（PIL 渲染 clean+preview+
写回 `director_draft_path`）。全程幂等：布局 JSON 在 → 复用；clean 图在 → 跳过渲染。

### 看板 API（dashboard/server.py）

| 路由 | 说明 |
|---|---|
| `GET  /api/director/layout?pid=&sb_id=` | 单镜布局 + 白模图 URL + 走位动画 URL（布局在而图缺时自动补渲） |
| `POST /api/director/layout/save` | 保存手动精修布局 → 校验 → 落盘 → 立即重渲染，返回图 URL |
| `POST /api/director/auto` | AI 排版：`{pid, sb_id}` 单镜 / `{pid, sb_ids:[...]}` 批量 / `{pid, missing_only:true}` 补齐缺失 |
| `GET  /api/director/library` | 姿势/景别/机位/运镜/走位/道具枚举库（前端编辑器数据源） |
| `GET  /api/director/animatic?pid=&sb_id=&force=` | 走位动画 GIF（按 layout mtime 缓存；布局变更后自动作废重渲） |
| `POST /api/generate_director_draft` | 旧版 LLM 生图草图（llm_image 兼容模式） |

## 四·五、机位卡 × 多机位 / 走位 × 视频提示词（与主流平台差距补齐）

四项能力（2026-09-29 追加，回归测试 `tests/test_director_console.py`）：

1. **机位卡驱动多机位候选**：`director_console.PIPELINE_CAM_MAP` 把管线机位名
   （wide/medium/closeup/over_shoulder/low_angle/high_angle）映射为导演台 camera 卡覆盖值，
   `camera_variant()` 据此为每个候选机位渲染**专属白模垫图** `{sb_id}_director_cam{angle}.jpg`
   （站位/姿势/走位不变，只有机位变）——不再所有候选共用同一张白模。
   反向 `pipeline_cam_angle()` 把机位卡翻译回管线机位名：
   - 主关键帧：`_clean_storyboard_prompt(layout_cam=...)` 注入「【机位·导演台机位卡】景别+视角」
     硬约束，主机位构图由导演台决定；
   - 候选池去重：`pipeline_master_run --cameras N` 的候选机位排除机位卡指定的主机位，避免重复。
2. **走位/运镜注入视频提示词**：`media._director_video_block()` 把布局编译成权威数据块注入
   阶段③ `generate_video_prompt`——镜头（景别/机位/非固定运镜）、逐条走位（同角色多段走位顺序
   均分时长、不同角色并行，0.0~8.0秒 的按秒区间+方向+类型+意图）、起始定格姿势、台词。
   LLM 的 [按秒动作分解] 必须与其逐条一致，防止生视频模型自由发挥走位。
3. **景深排序绘制**：`_draw` 把道具与假人合并按 y（景深）升序（远→近）绘制，近处角色/道具
   正确遮挡远处元素，修复"远处假人浮在近处道具之上"的穿帮。
4. **走位动画（animatic）**：
   - 渲染器：`animatic_layouts()` 按 smoothstep 缓动逐帧插值（t=0 定格=关键帧姿势与位置，
     同角色多段走位逐段接管、定位取关键帧坐标而非任何一段的 from；移动中切换 walking/running
     姿势，位移类到达后回站立）；`render_animatic()` 输出 GIF
     `{sb_id}_director_anim.gif`（构图视图逐帧走位 + 俯视小窗恒显完整路线 + 运镜视窗仿真，
     按 layout mtime 缓存，临时文件原子替换落盘，按 (pid,sb_id) 加锁串行）；
   - **运镜视窗仿真**：机位卡运镜 ≠ static 时，GIF 每帧按 `_CAM_VIEW` 的 (scale,cx,cy) 窗口
     crop+缩放——push/pull 推拉、pan_left/right 左右摇、tilt_up/down 上下摇、follow 跟随缓推、
     handheld 确定性正弦抖动，把"运镜"从提示词变成看得见的预演；
   - 前端：导演台「🎞 播放走位动画」本地实时插值播放（与后端同一时间轴规则，不消耗服务端），
     底部对比区第三栏「走位动画」面板展示服务端 GIF（「生成走位动画」按钮 / 保存后自动作废）。
5. **2026-10-02 体检修复**：server 尾部 main() 双定义与死代码清理；多机位候选中间文件
   `{sb_id}_{机位|main}_cand{idx}.jpg` 带机位防并发互踩；GIF 原子写+渲染锁+删除兜底
   （Windows 句柄占用不再误报保存失败）；layout JSON 原子写；`_body`/`/api/log` 非法输入
   显式 400、POST 分发顶层 500 兜底；`_depth_key` 让 y=0 不再被折叠成中景；编辑器 SVG
   改为与白模一致的景深画家算法（未选中箭头置底、选中置顶）；预演时长钳制统一 2~8s；
   关弹窗/保存时立即停走位动画的 rAF；走位数据块对位移类补"到达后站定"。

## 五、导演台 UI（dashboard/index.html「🎬 导演台」）

入口：② 分镜关键帧工具栏「🎬 导演台（白模预演）」/ 分镜详情弹窗「打开导演台」/ 流程视图 🎬 步骤卡。

```
┌ 顶栏：分镜# · 角色/走位数 · 来源 │ ✨AI排布缺失白模 │ ✕ ┐
├ 胶片条：22 镜缩略图（白模✓/关键帧/未生成），点击切换 ┤
├ 左栏            │ 中栏                       │ 右栏           ┤
│ 📋 分镜信息      │ [构图视图][俯视走位图]      │ 🧍 假人列表+添加 │
│ 🎥 摄影机位卡    │ [🎞 播放走位动画]           │ 🤸 姿势网格(18) │
│   景别/机位/运镜 │  SVG 交互画布：            │ 🧭 朝向8向拨盘  │
│   主体           │  拖假人改站位(x/y)         │ 📐 景深/身高/情绪│
│ 🏞 场景搭建      │  拖箭头端点改走位          │ 📦 道具列表+添加 │
│   名称/地平线    │  拖道具/机位改布局         │ 🏃 走位列表+添加 │
│   台词/备注      ├ 底部对比：白模预演 | 正式关键帧 | 走位动画GIF ┤
├ 底栏：◀上一镜 下一镜▶ │ 🎬以白模垫图重做关键帧 │ ✨AI自动排版本镜 │ 💾保存并渲染白模 ┤
```

前端 SVG 渲染与后端 PIL **镜像同一套几何数学与姿势关节表**（枚举库由 `/api/director/library`
下发），编辑所见即保存所得；「保存并渲染白模」后由服务端 PIL 输出权威白模图并回填缩略图。

## 六、历史问题修复

- `dashboard/index.html`：原导演台按钮 `genDraft/saveStickman/toggleStickmanEditor` 只有 onclick
  无函数定义（点击即 ReferenceError）→ 全部重写为导演台入口；
- `dashboard/server.py`：`generate_director_draft` 误用 `build_state`（必抛异常）→ 新增
  `_build_media` 真实构造管线；`/api/update_stickman` 重复注册两次、`update_stickman_json` 与
  重复 `main()` 定义在 `__main__` 之后 → 移除死代码；
- `drama_factory/workspace.py`：`director_draft_path` 未纳入分镜记录规范化 → 已补；
- `drama_factory/director_stickman.py`（无调用方的死代码）→ 由 `director_console.py` 取代（保留原文件不删）。

## 七、使用建议

1. **自动**：管线跑阶段② 即自动产出全部分镜白模（默认开启，`--draft-mode off` 可关）；
2. **精修**：进入导演台 → 选中假人改姿势/朝向/景深 → 拖动调站位 → 「保存并渲染白模」；
3. **重生成**：满意后点「🎬 以白模垫图重做关键帧」（自动删除关键帧并重跑阶段②）；
4. **批量**：新项目分镜写好后，在导演台顶栏点「✨ AI 排布缺失白模」（每镜一次 LLM 文本调用，
   零生图额度）。
