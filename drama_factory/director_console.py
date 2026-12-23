# -*- coding: utf-8 -*-
"""导演台（Director Console）白模预演模块。

在生成分镜关键帧之前，把「人物站位 / 姿势 / 走位 / 机位 / 场景搭建」结构化为
一份 layout JSON，再由 PIL 程序化渲染成白模预演图（previz），作为关键帧生成的
0 号位参考图（垫图），强制锚定最终画面的人数、站位、比例与视角。

与旧版 LLM 生图草图的差异：
- 结构化：layout JSON 可被 AI 生成、可被导演台 UI 人工精修、可重复渲染；
- 确定性：同一 layout 永远渲出同一张图，不掷骰子；
- 双视图：构图视图（摄影机所见）+ 俯视走位图（机位/走位/遮挡关系）；
- 双版本：clean（纯线稿，给生图模型当参考）+ preview（带标注，给导演看）。

layout JSON schema（v2）：
{
  "version": 2,
  "sb_id": 12,
  "camera": {"shot_size": "wide", "angle": "eye", "move": "static",
              "target": "女主", "pos": [0.5, 1.1], "facing": -90},
  "scene":  {"name": "地下车库", "horizon_y": 0.45,
              "props": [{"name": "奔驰车", "type": "car", "x": 0.68, "y": 0.62, "w": 1.0}]},
  "characters": [{"name": "女主", "asset_id": 73, "x": 0.3, "y": 0.55,
                   "facing": 90, "pose": "pointing", "emotion": "愤怒", "h": 1.0}],
  "motions": [{"char": "女主", "from": [0.3, 0.55], "to": [0.55, 0.58],
                "type": "walk", "label": "走向奔驰车"}],
  "dialogue": "……谁把我的车封了？",
  "notes": "低角度强调压抑感",
  "source": "llm|manual|default",
  "canvas": {"w": 1312, "h": 736}   # 渲染时自动回填
}

坐标约定（与前端 SVG 编辑器镜像一致）：
- characters[].x/y、motions from/to、props x/y 均为 0~1 归一化：x 左→右；
  y 是「景深」，0 = 画面深处（地平线附近，人小），1 = 镜头前（人大）。
- facing 为俯视图角度（度）：0=画面右，90=面向镜头，180=画面左，270=背对镜头。
- 姿势关节以身高 H 为单位，y 向上、x 为角色面朝方向（渲染时按 facing 镜像）。
"""
from __future__ import annotations

import math
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

# ─────────────────────────────────────────────────────────────
# 枚举库（LLM 排版与前端编辑器共用同一份定义）
# ─────────────────────────────────────────────────────────────

# 姿势库：关节坐标以身高 H 为单位（y 向上、0=脚底；+x=面朝方向）
def _p(head, neck, chest, pelvis, l_elbow, l_hand, r_elbow, r_hand,
       l_knee, l_foot, r_knee, r_foot, label="", emotion=""):
    return {
        "label": label, "emotion": emotion,
        "joints": {"head": head, "neck": neck, "chest": chest, "pelvis": pelvis,
                   "l_elbow": l_elbow, "l_hand": l_hand, "r_elbow": r_elbow, "r_hand": r_hand,
                   "l_knee": l_knee, "l_foot": l_foot, "r_knee": r_knee, "r_foot": r_foot},
    }

POSE_LIBRARY = {
    "standing":        _p((0, .92), (0, .83), (0, .75), (0, .52), (-.10, .62), (-.10, .47), (.10, .62), (.10, .47), (-.06, .26), (-.07, 0), (.06, .26), (.07, 0), "站立"),
    "walking":         _p((0, .92), (0, .83), (0, .74), (0, .52), (-.13, .60), (-.16, .46), (.14, .63), (.19, .50), (-.16, .26), (-.26, .02), (.14, .27), (.22, 0), "行走"),
    "running":         _p((.05, .90), (.04, .82), (.03, .73), (.01, .52), (-.12, .64), (-.05, .52), (.16, .60), (.24, .48), (-.20, .30), (-.30, .10), (.20, .24), (.30, .04), "奔跑"),
    "sitting":         _p((0, .74), (0, .66), (0, .58), (0, .42), (-.10, .48), (-.02, .42), (.10, .48), (.03, .42), (.14, .40), (.15, .02), (.19, .40), (.21, .02), "坐姿"),
    "sitting_floor":   _p((0, .62), (0, .55), (0, .48), (0, .30), (-.12, .36), (-.04, .28), (.12, .36), (.05, .28), (.28, .18), (.34, .02), (.32, .16), (.38, .02), "席地而坐"),
    "kneeling":        _p((0, .72), (0, .64), (0, .56), (.04, .38), (-.10, .46), (-.10, .34), (.12, .48), (.14, .36), (.02, .10), (-.08, .02), (.10, .10), (.20, .02), "跪姿"),
    "kneeling_crying": _p((0, .70), (0, .62), (0, .54), (0, .34), (-.14, .52), (.02, .66), (.16, .52), (.05, .66), (.00, .10), (-.10, .02), (.12, .10), (.22, .02), "跪地痛哭", "痛哭"),
    "pointing":        _p((0, .92), (0, .83), (0, .75), (0, .52), (-.10, .62), (-.12, .48), (.14, .68), (.34, .74), (-.06, .26), (-.07, 0), (.06, .26), (.07, 0), "指向"),
    "shouting":        _p((0, .93), (0, .84), (0, .76), (0, .52), (-.18, .72), (-.26, .86), (.18, .72), (.26, .86), (-.07, .26), (-.08, 0), (.07, .26), (.08, 0), "呐喊", "激动"),
    "waving":          _p((0, .92), (0, .83), (0, .75), (0, .52), (-.10, .62), (-.10, .48), (.16, .72), (.22, .88), (-.06, .26), (-.07, 0), (.06, .26), (.07, 0), "挥手"),
    "thinking":        _p((0, .92), (0, .83), (0, .75), (0, .52), (-.12, .60), (-.12, .46), (.14, .64), (.10, .84), (-.06, .26), (-.07, 0), (.06, .26), (.07, 0), "思考"),
    "arms_crossed":    _p((0, .92), (0, .83), (0, .75), (0, .52), (-.16, .57), (.09, .64), (.16, .57), (-.09, .64), (-.06, .26), (-.07, 0), (.06, .26), (.07, 0), "抱臂"),
    "hands_up":        _p((0, .92), (0, .83), (0, .75), (0, .52), (-.14, .80), (-.18, .98), (.14, .80), (.18, .98), (-.07, .26), (-.08, 0), (.07, .26), (.08, 0), "举手"),
    "crouching":       _p((.02, .52), (.02, .45), (.02, .38), (0, .22), (-.12, .30), (-.04, .22), (.14, .32), (.06, .24), (-.14, .14), (-.06, .02), (.16, .16), (.24, .02), "蹲下"),
    "fighting":        _p((.04, .90), (.03, .82), (.02, .74), (0, .52), (-.14, .62), (-.18, .50), (.16, .70), (.36, .72), (-.18, .26), (-.24, .02), (.14, .26), (.22, .02), "出拳", "愤怒"),
    "reaching":        _p((0, .92), (0, .83), (0, .75), (0, .52), (-.10, .62), (-.12, .48), (.14, .66), (.32, .60), (-.06, .26), (-.07, 0), (.06, .26), (.07, 0), "伸手"),
    "lying":           _p((-.42, .08), (-.32, .09), (-.22, .10), (.02, .09), (-.34, .16), (-.26, .18), (-.30, .04), (-.22, .04), (.24, .06), (.44, .02), (.28, .08), (.48, .04), "躺倒"),
    "falling":         _p((-.18, .44), (-.12, .40), (-.06, .36), (.04, .26), (-.20, .30), (-.26, .20), (.10, .30), (.16, .24), (.14, .14), (.28, .06), (.18, .16), (.32, .10), "摔倒"),
}

SHOT_SIZES = {
    "extreme_wide":    {"label": "大远景", "en": "extreme wide", "factor": 0.50,
                        "desc": "人物很小，环境占绝对主体，交代空间"},
    "wide":            {"label": "远景全景", "en": "wide", "factor": 0.75,
                        "desc": "人物全身可见，完整展现环境与站位关系"},
    "medium":          {"label": "中景", "en": "medium", "factor": 1.0,
                        "desc": "人物膝盖/腰部以上，兼顾表情与肢体"},
    "closeup":         {"label": "近景特写", "en": "close-up", "factor": 1.55,
                        "desc": "人物胸部以上充满画面，聚焦表情"},
    "extreme_closeup": {"label": "大特写", "en": "extreme close-up", "factor": 2.40,
                        "desc": "面部/局部充满全画面"},
    "over_shoulder":   {"label": "过肩", "en": "over-the-shoulder", "factor": 1.0,
                        "desc": "以前景角色肩背为框观看主体"},
}

CAMERA_ANGLES = {
    "eye":   {"label": "平视", "en": "eye level", "desc": "正常视角，客观叙事"},
    "low":   {"label": "仰拍", "en": "low angle", "desc": "低机位上拍，主体显高大威压"},
    "high":  {"label": "俯拍", "en": "high angle", "desc": "高机位下拍，主体显渺小弱势"},
    "bird":  {"label": "鸟瞰", "en": "bird view", "desc": "近乎垂直俯瞰，强调空间布局"},
    "dutch": {"label": "斜角", "en": "dutch angle", "desc": "倾斜构图，不安/紧张感"},
}

CAMERA_MOVES = {
    "static":    {"label": "固定", "en": "static"},
    "push":      {"label": "推进", "en": "push in"},
    "pull":      {"label": "拉远", "en": "pull out"},
    "pan_left":  {"label": "左摇", "en": "pan left"},
    "pan_right": {"label": "右摇", "en": "pan right"},
    "tilt_up":   {"label": "上摇", "en": "tilt up"},
    "tilt_down": {"label": "下摇", "en": "tilt down"},
    "follow":    {"label": "跟随", "en": "follow"},
    "handheld":  {"label": "手持", "en": "handheld"},
}

MOTION_TYPES = {
    "walk":    {"label": "走入/走过", "en": "walk"},
    "run":     {"label": "跑动", "en": "run"},
    "rush":    {"label": "冲向", "en": "rush"},
    "retreat": {"label": "后退", "en": "retreat"},
    "turn":    {"label": "转身", "en": "turn"},
    "enter":   {"label": "入画", "en": "enter frame"},
    "exit":    {"label": "出画", "en": "exit frame"},
}

# 走位类型 → 移动过程中使用的姿势（到达后：位移类回到站立，转身/原地类保持原姿势）
MOTION_POSE = {
    "walk": "walking", "enter": "walking", "exit": "walking",
    "retreat": "walking", "run": "running", "rush": "running",
    "turn": "standing",
}
LOCOMOTION_TYPES = ("walk", "enter", "exit", "retreat", "run", "rush")

# 管线多机位候选名（media.CAMERA_ANGLES 键）→ 导演台 camera 卡覆盖值。
# 用于多机位候选：每个候选机位渲染专属白模垫图，构图参考与机位严格一致
PIPELINE_CAM_MAP = {
    "wide":          {"shot_size": "wide",          "angle": "eye"},
    "medium":        {"shot_size": "medium",        "angle": "eye"},
    "closeup":       {"shot_size": "closeup",       "angle": "eye"},
    "over_shoulder": {"shot_size": "over_shoulder", "angle": "eye"},
    "low_angle":     {"shot_size": "medium",        "angle": "low"},
    "high_angle":    {"shot_size": "wide",          "angle": "high"},
}
# 导演台景别 → 管线机位名（主关键帧机位提示、候选池去重用；仰/俯视角优先）
_SHOT_TO_PIPELINE = {"extreme_wide": "wide", "wide": "wide", "medium": "medium",
                     "closeup": "closeup", "extreme_closeup": "closeup",
                     "over_shoulder": "over_shoulder"}


def camera_variant(layout: dict, cam_angle: str) -> dict:
    """复制布局并把 camera 卡覆盖为指定管线机位（站位/姿势/走位不变）。"""
    import copy
    over = PIPELINE_CAM_MAP.get(cam_angle)
    if not over:
        raise ValueError(f"未知管线机位: {cam_angle}")
    v = copy.deepcopy(layout)
    v.setdefault("camera", {}).update(over)
    v.pop("_anim", None)
    return v


def pipeline_cam_angle(layout: dict | None) -> str | None:
    """导演台机位卡 → 管线机位名（wide/medium/closeup/over_shoulder/low_angle/high_angle）。"""
    cam = (layout or {}).get("camera") or {}
    if cam.get("angle") == "low":
        return "low_angle"
    if cam.get("angle") == "high":
        return "high_angle"
    return _SHOT_TO_PIPELINE.get(cam.get("shot_size"))

# 道具白模：(相对身高宽倍数, 相对身高高倍数, 默认离地高倍数)
PROP_TYPES = {
    "car":     {"label": "车辆", "w": 2.3, "h": 0.60, "lift": 0.0},
    "pillar":  {"label": "柱子", "w": 0.12, "h": 1.05, "lift": 0.0},
    "door":    {"label": "门", "w": 0.42, "h": 0.78, "lift": 0.0},
    "window":  {"label": "窗", "w": 0.60, "h": 0.50, "lift": 0.35},
    "table":   {"label": "桌子", "w": 1.0, "h": 0.42, "lift": 0.0},
    "chair":   {"label": "椅子", "w": 0.40, "h": 0.45, "lift": 0.0},
    "sofa":    {"label": "沙发", "w": 1.6, "h": 0.50, "lift": 0.0},
    "bed":     {"label": "床", "w": 1.9, "h": 0.32, "lift": 0.0},
    "box":     {"label": "箱体", "w": 0.50, "h": 0.35, "lift": 0.0},
    "tv":      {"label": "电视/屏", "w": 0.90, "h": 0.50, "lift": 0.30},
    "plant":   {"label": "绿植", "w": 0.40, "h": 0.55, "lift": 0.0},
    "counter": {"label": "柜台", "w": 1.4, "h": 0.55, "lift": 0.0},
    "stairs":  {"label": "楼梯", "w": 1.2, "h": 0.60, "lift": 0.0},
    "wall":    {"label": "墙面", "w": 2.5, "h": 1.20, "lift": 0.0},
    "screen":  {"label": "手机/小屏", "w": 0.18, "h": 0.32, "lift": 0.55},
    "generic": {"label": "通用块", "w": 0.80, "h": 0.40, "lift": 0.0},
}

CHAR_COLORS = ["#c0392b", "#1f6fa8", "#2e7d4f", "#7d4fa0", "#b9770e", "#5d6d7e"]

CANVAS_16_9 = (1312, 736)


def canvas_for_ratio(ratio: str):
    r = (ratio or "16:9").strip()
    if r == "9:16":
        return (736, 1304)
    if r == "1:1":
        return (1000, 1000)
    if r == "4:3":
        return (1200, 900)
    return CANVAS_16_9


# ─────────────────────────────────────────────────────────────
# layout 校验与默认值
# ─────────────────────────────────────────────────────────────
def _clamp(v, lo, hi, default):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def default_layout(sb: dict, assets: list[dict] | None = None, ratio: str = "16:9") -> dict:
    """从分镜记录 + 出场资产生成一份可用的初始布局（扇形排布站立）。"""
    assets = assets or []
    roles = [a for a in assets if a.get("type") == "role"]
    scene_assets = [a for a in assets if a.get("type") == "scene"]
    tools = [a for a in assets if a.get("type") not in ("role", "scene")]
    chars = []
    n = len(roles)
    for i, a in enumerate(roles):
        spread = 0.7 / max(n, 1)
        x = 0.15 + spread * i + (spread * 0.5 if n > 1 else 0.35)
        chars.append({
            "name": a.get("name") or f"角色{i + 1}", "asset_id": a.get("id"),
            "x": round(min(x, 0.85), 3), "y": 0.6 if i % 2 == 0 else 0.45,
            "facing": 90, "pose": "standing", "emotion": "", "h": 1.0,
        })
    props = []
    if scene_assets:
        props.append({"name": scene_assets[0].get("name") or "场景",
                      "type": "wall", "x": 0.5, "y": 0.12, "w": 2.2})
    for i, a in enumerate(tools[:3]):
        props.append({"name": a.get("name") or f"道具{i + 1}", "type": "generic",
                      "x": 0.62 + i * 0.12, "y": 0.55, "w": 1.0})
    return {
        "version": 2, "sb_id": sb.get("id"),
        "camera": {"shot_size": "wide", "angle": "eye", "move": "static",
                   "target": chars[0]["name"] if chars else None,
                   "pos": [0.5, 1.1], "facing": -90},
        "scene": {"name": (scene_assets[0].get("name") if scene_assets else "") or "",
                  "horizon_y": 0.42, "props": props},
        "characters": chars, "motions": [],
        "dialogue": "", "notes": "",
        "source": "default", "canvas": {"w": canvas_for_ratio(ratio)[0],
                                        "h": canvas_for_ratio(ratio)[1]},
    }


def validate_layout(layout: dict, role_names: list[str] | None = None) -> tuple[bool, list[str], dict]:
    """校验并修复 layout；返回 (ok, issues, fixed_layout)。

    role_names：出场角色资产名单（用于人数硬约束检查与 name→asset_id 对齐）。
    """
    issues: list[str] = []
    L = layout if isinstance(layout, dict) else {}
    # 空/非 dict 布局整体兜底：所有子结构走下方默认值填充
    L.setdefault("camera", {})
    L.setdefault("scene", {})

    cam = L.get("camera") if isinstance(L.get("camera"), dict) else {}
    if cam.get("shot_size") not in SHOT_SIZES:
        if cam.get("shot_size"):
            issues.append(f"camera.shot_size 非法: {cam.get('shot_size')}")
        cam["shot_size"] = "wide"
    if cam.get("angle") not in CAMERA_ANGLES:
        cam["angle"] = "eye"
    if cam.get("move") not in CAMERA_MOVES:
        cam["move"] = "static"
    try:
        pos = cam.get("pos")
        cam["pos"] = [_clamp(pos[0], -0.2, 1.2, 0.5), _clamp(pos[1], -0.2, 1.4, 1.1)] \
            if isinstance(pos, (list, tuple)) and len(pos) == 2 else [0.5, 1.1]
    except Exception:
        cam["pos"] = [0.5, 1.1]
    cam["facing"] = _clamp(cam.get("facing"), -360, 360, -90)
    L["camera"] = cam

    sc = L.get("scene") if isinstance(L.get("scene"), dict) else {}
    sc["name"] = str(sc.get("name") or "")[:40]
    sc["horizon_y"] = _clamp(sc.get("horizon_y"), 0.15, 0.75, 0.42)
    props = []
    for p in (sc.get("props") or [])[:8]:
        if not isinstance(p, dict):
            continue
        ptype = p.get("type") if p.get("type") in PROP_TYPES else "generic"
        props.append({"name": str(p.get("name") or PROP_TYPES[ptype]["label"])[:24],
                      "type": ptype,
                      "x": _clamp(p.get("x"), 0.02, 0.98, 0.5),
                      "y": _clamp(p.get("y"), 0.05, 1.0, 0.5),
                      "w": _clamp(p.get("w"), 0.3, 3.0, 1.0)})
    sc["props"] = props
    L["scene"] = sc

    chars = []
    for i, raw in enumerate(list(L.get("characters") or [])[:6]):
        if not isinstance(raw, dict):
            continue
        c = dict(raw)
        pose = c.get("pose") if c.get("pose") in POSE_LIBRARY else "standing"
        if c.get("pose") not in POSE_LIBRARY and c.get("pose"):
            issues.append(f"角色{c.get('name')} pose 非法: {c.get('pose')} → standing")
        try:
            f = float(c.get("facing", 90)) % 360
        except (TypeError, ValueError):
            f = 90.0
        chars.append({"name": str(c.get("name") or f"角色{i + 1}")[:16],
                      "asset_id": c.get("asset_id"),
                      "x": _clamp(c.get("x"), 0.03, 0.97, 0.3 + 0.2 * (len(chars) % 3)),
                      "y": _clamp(c.get("y"), 0.05, 1.0, 0.55),
                      "facing": round(f, 1), "pose": pose,
                      "emotion": str(c.get("emotion") or "")[:10],
                      "h": _clamp(c.get("h"), 0.5, 1.6, 1.0)})
    L["characters"] = chars

    names = [c["name"] for c in chars]
    motions = []
    for m in (L.get("motions") or [])[:4]:
        if not isinstance(m, dict) or m.get("char") not in names:
            continue
        mtype = m.get("type") if m.get("type") in MOTION_TYPES else "walk"
        frm, to = m.get("from"), m.get("to")

        def _pt(v, dv):
            return [_clamp(v[0], 0.0, 1.0, dv[0]), _clamp(v[1], 0.0, 1.0, dv[1])] \
                if isinstance(v, (list, tuple)) and len(v) == 2 else list(dv)
        c0 = next((c for c in chars if c["name"] == m.get("char")), chars[0] if chars else None)
        base = [c0["x"], c0["y"]] if c0 else [0.3, 0.5]
        motions.append({"char": m["char"], "from": _pt(frm, base), "to": _pt(to, base),
                        "type": mtype, "label": str(m.get("label") or "")[:20]})
    L["motions"] = motions

    L["dialogue"] = str(L.get("dialogue") or "")[:60]
    L["notes"] = str(L.get("notes") or "")[:80]
    L["version"] = 2

    # 人数硬约束：与出场 role 资产对齐
    if role_names:
        if not chars and role_names:
            issues.append(f"分镜有 {len(role_names)} 个出场角色，但 layout 无任何角色")
        elif len(chars) != len(role_names):
            issues.append(f"角色数不匹配: layout {len(chars)} vs 资产 {len(role_names)}")
        # name → asset_id 对齐（模糊包含匹配）
        for c in chars:
            if c.get("asset_id"):
                continue
            hit = next((n for n in role_names if n and (n in c["name"] or c["name"] in n)), None)
            if hit is not None:
                c["name"] = hit
    return (len(issues) == 0), issues, L


# ─────────────────────────────────────────────────────────────
# 走位动画（animatic）：按 motions 插值角色位置/姿势，产出逐帧布局
# ─────────────────────────────────────────────────────────────
def _ease(t) -> float:
    """smoothstep 缓动：起步加速、收步减速，接近真人走动节奏。"""
    t = max(0.0, min(1.0, float(t)))
    return t * t * (3 - 2 * t)


def animatic_layouts(layout: dict, seconds: float | None = None,
                     fps: float = 4.0) -> list[dict]:
    """产出走位动画的逐帧 layout 副本序列（时间轴 t∈[0,1]）。

    同一角色的多段走位按顺序均分时间片；不同角色的走位并行发生。
    t=0 全员位于起始站位（=关键帧定格），t=1 走位角色全部到达 to 终点。
    帧内 _anim/_anim_t 标记供渲染器区分（构图视图不再画静态箭头）。"""
    import copy
    by_char: dict[str, list[dict]] = {}
    for m in layout.get("motions") or []:
        by_char.setdefault(m.get("char"), []).append(m)
    n = max(2, min(40, int(round(max(2.0, seconds or 4.0) * fps)) + 1))
    out = []
    for f in range(n):
        t = f / (n - 1)
        L = copy.deepcopy(layout)
        for ch in L.get("characters") or []:
            ms = by_char.get(ch.get("name")) or []
            if not ms:
                continue
            bx, by = ch.get("x", 0.3), ch.get("y", 0.55)
            x, y, pose = bx, by, ch.get("pose") or "standing"
            for i, m in enumerate(ms):
                a, b = i / len(ms), (i + 1) / len(ms)
                frm = list(m.get("from") or [bx, by])
                to = list(m.get("to") or [bx, by])
                if t >= b:
                    x, y = to[0], to[1]
                    if i == len(ms) - 1 and m.get("type") in LOCOMOTION_TYPES:
                        pose = "standing"
                elif t > a:  # 严格大于：t=0 定格帧保持原姿势（与关键帧一致）
                    e = _ease((t - a) / (b - a))
                    x, y = frm[0] + (to[0] - frm[0]) * e, frm[1] + (to[1] - frm[1]) * e
                    pose = MOTION_POSE.get(m.get("type"), pose)
                    break  # 已处于本段插值，后续时间片不得覆盖（多段走位逐段接管）
                else:
                    break  # t <= a：本段未开始，定格在关键帧位置与姿势（此前各段已 to 到位）
            ch["x"], ch["y"], ch["pose"] = round(x, 4), round(y, 4), pose
        L["_anim"] = True
        L["_anim_t"] = round(t, 3)
        out.append(L)
    return out


# ─────────────────────────────────────────────────────────────
# 渲染
# ─────────────────────────────────────────────────────────────
def _font(size: int):
    for name in ("msyh.ttc", "msyh.ttf", "simhei.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(f"C:/Windows/Fonts/{name}", size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


_FONTS: dict[int, ImageFont.FreeTypeFont] = {}


def _f(size: int):
    if size not in _FONTS:
        _FONTS[size] = _font(size)
    return _FONTS[size]


class DirectorConsole:
    """白模渲染器。render() 同时产出 clean（供生图垫图）与 preview（供导演看）。"""

    MARGIN_X = 80       # 构图视图左右安全边距
    GROUND_MIN = 36     # 地平线以下的最小地面高度

    # ── 几何（与前端编辑器镜像的同一套数学）──
    @staticmethod
    def char_ground(canvas, horizon_y: float, y: float):
        W, H = canvas
        hy = horizon_y * H
        return hy + DirectorConsole.GROUND_MIN + y * (H - DirectorConsole.GROUND_MIN - hy)

    @staticmethod
    def char_x(canvas, x: float):
        return DirectorConsole.MARGIN_X + x * (canvas[0] - 2 * DirectorConsole.MARGIN_X)

    @staticmethod
    def body_height(canvas, horizon_y: float, y: float, shot_size: str, h: float = 1.0):
        factor = SHOT_SIZES.get(shot_size, SHOT_SIZES["wide"])["factor"]
        return (95 + 400 * y) * factor * max(0.5, min(1.6, h or 1.0))

    @classmethod
    def _joints_px(cls, canvas, horizon_y, ch, shot_size):
        """姿势关节 → 画布像素坐标（含 facing 镜像）。返回 (joints, bh, cx, gy, mirror)。"""
        pose = POSE_LIBRARY.get(ch.get("pose") or "standing", POSE_LIBRARY["standing"])
        bh = cls.body_height(canvas, horizon_y, ch.get("y", 0.55), shot_size, ch.get("h", 1.0))
        cx = cls.char_x(canvas, ch.get("x", 0.3))
        gy = cls.char_ground(canvas, horizon_y, ch.get("y", 0.55))
        facing = float(ch.get("facing", 90) or 90)
        rad = math.radians(facing)
        mirror = -1 if math.cos(rad) < -0.15 else 1
        out = {}
        for key, (dx, dy) in pose["joints"].items():
            out[key] = (cx + dx * bh * mirror, gy - dy * bh)
        return out, bh, cx, gy, mirror

    @staticmethod
    def _facing_view(facing: float):
        """返回 (front, back, side)：面向镜头/背对/侧面。"""
        f = float(facing) if facing is not None else 90.0
        rad = math.radians(f)
        s, c = math.sin(rad), math.cos(rad)
        return s > 0.3, s < -0.3, abs(s) <= 0.3

    # ── 主入口 ──
    @classmethod
    def render(cls, layout: dict, out_clean: str | Path | None = None,
               out_preview: str | Path | None = None) -> dict:
        canvas = layout.get("canvas") or {}
        W = int(canvas.get("w") or CANVAS_16_9[0])
        H = int(canvas.get("h") or CANVAS_16_9[1])
        paths = {}
        if out_clean:
            im = cls._draw(layout, (W, H), annotated=False)
            Path(out_clean).parent.mkdir(parents=True, exist_ok=True)
            im.save(out_clean, quality=95)
            paths["clean"] = str(out_clean)
        if out_preview:
            im = cls._draw(layout, (W, H), annotated=True)
            Path(out_preview).parent.mkdir(parents=True, exist_ok=True)
            im.save(out_preview, quality=95)
            paths["preview"] = str(out_preview)
        return paths

    # ── 运镜视窗：把机位卡的推拉摇移在 animatic 中可视化 ──
    # 每种运镜映射为 (scale, cx, cy) 窗口参数（占画布比例），p∈[0,1] 为进度；
    # 窗口恒定输出尺寸，crop+缩放模拟推近/拉远/摇镜，运镜过程确定性可复现。
    _CAM_VIEW = {
        "push":      lambda p: (1.00 - 0.22 * p, 0.5, 0.5),
        "pull":      lambda p: (0.78 + 0.22 * p, 0.5, 0.5),
        "pan_left":  lambda p: (0.80, 0.60 - 0.20 * p, 0.5),
        "pan_right": lambda p: (0.80, 0.40 + 0.20 * p, 0.5),
        "tilt_up":   lambda p: (0.80, 0.5, 0.60 - 0.20 * p),
        "tilt_down": lambda p: (0.80, 0.5, 0.40 + 0.20 * p),
        "follow":    lambda p: (1.00 - 0.14 * p, 0.5, 0.5),
        "handheld":  lambda p: (0.90, 0.5 + 0.012 * math.sin(6 * math.pi * p),
                                0.5 + 0.012 * math.sin(4 * math.pi * p + 1.3)),
    }

    @classmethod
    def _apply_cam_window(cls, im: Image.Image, move: str, p: float) -> Image.Image:
        W, H = im.size
        s, cx, cy = cls._CAM_VIEW[move](p)
        ow, oh = max(240, int(W * 0.78)), max(240, int(H * 0.78))
        w, h = max(ow, int(W * s)), max(oh, int(H * s))
        left = min(max(cx * W - w / 2, 0.0), W - w)
        top = min(max(cy * H - h / 2, 0.0), H - h)
        box = (int(left), int(top), int(left) + w, int(top) + h)
        return im.crop(box).resize((ow, oh), Image.LANCZOS)

    @classmethod
    def render_animatic(cls, layout: dict, out_gif: str | Path,
                        seconds: float | None = None, fps: float = 4.0,
                        scale: float = 0.72) -> dict:
        """渲染走位动画 GIF：构图视图逐帧插值走位 + 俯视小窗恒显完整路线 + 运镜视窗仿真。

        GIF 先写临时文件再原子替换，避免并发请求交错写出坏文件被 mtime 缓存收养。"""
        canvas = layout.get("canvas") or {}
        W = int(canvas.get("w") or CANVAS_16_9[0])
        H = int(canvas.get("h") or CANVAS_16_9[1])
        sw, sh = max(360, int(W * scale)), max(360, int(H * scale))
        frames_layout = animatic_layouts(layout, seconds=seconds, fps=fps)
        dur_ms = max(80, int(1000 * (seconds or 4.0) / len(frames_layout)))
        move = (layout.get("camera") or {}).get("move") or "static"
        has_view = move in cls._CAM_VIEW
        frames = []
        for idx, L in enumerate(frames_layout):
            L["canvas"] = {"w": sw, "h": sh}
            im = cls._draw(L, (sw, sh), annotated=True)
            if has_view and len(frames_layout) > 1:
                im = cls._apply_cam_window(im, move, idx / (len(frames_layout) - 1))
            frames.append(im)
        out_gif = Path(out_gif)
        out_gif.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_gif.with_name(out_gif.name + ".tmp")
        try:
            frames[0].save(tmp, save_all=True, append_images=frames[1:],
                           duration=dur_ms, loop=0, format="GIF")
            os.replace(tmp, out_gif)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        return {"gif": str(out_gif), "frames": len(frames)}

    @staticmethod
    def _depth_key(obj) -> float:
        """景深排序键：y=0 是合法的"最远端"，不得被 or 兜底折叠成中景。"""
        try:
            return float(obj.get("y"))
        except (TypeError, ValueError):
            return 0.5

    # ── 画布组装 ──
    @classmethod
    def _draw(cls, layout, canvas, annotated: bool) -> Image.Image:
        W, H = canvas
        im = Image.new("RGB", canvas, (255, 255, 255))
        d = ImageDraw.Draw(im, "RGBA")
        try:
            horizon = float((layout.get("scene") or {}).get("horizon_y", 0.42))
        except (TypeError, ValueError):
            horizon = 0.42
        shot = (layout.get("camera") or {}).get("shot_size", "wide")

        cls._draw_ground(d, canvas, horizon)
        # 走位箭头只画在标注版——clean 版是给生图模型的参考线稿，
        # 箭头元素有泄漏进成片的风险，移动意图由行走/奔跑姿势本身表达。
        # 动画帧（_anim）构图视图不画静态箭头（俯视小窗仍显示完整走位路线）
        if annotated and not layout.get("_anim"):
            cls._draw_motions(d, canvas, horizon, shot, layout, annotated)
        # 景深排序绘制：道具与假人合并按 y（景深）升序（远→近）绘制，
        # 近处元素正确遮挡远处元素，修复"远处假人浮在近处道具之上"的穿帮
        items = ([("p", p) for p in (layout.get("scene") or {}).get("props") or []]
                 + [("c", c) for c in layout.get("characters") or []])
        items.sort(key=lambda it: cls._depth_key(it[1]))
        palette = cls._palette(layout)
        for kind, obj in items:
            if kind == "p":
                cls._draw_prop(d, canvas, horizon, shot, obj, annotated)
            else:
                cls._draw_character(d, canvas, horizon, shot, palette, obj, annotated)
        if (layout.get("camera") or {}).get("shot_size") == "over_shoulder" \
                and len(layout.get("characters") or []) >= 2:
            cls._draw_over_shoulder(d, canvas)
        if annotated:
            cls._draw_top_view(d, canvas, layout)
            cls._draw_info(d, canvas, layout)
        return im

    @staticmethod
    def _draw_ground(d, canvas, horizon):
        W, H = canvas
        hy = horizon * H
        d.line([(0, hy), (W, hy)], fill=(185, 190, 198), width=2)

    # ── 道具 / 场景搭建（单个）──
    @classmethod
    def _draw_prop(cls, d, canvas, horizon, shot, p, annotated):
        W, H = canvas
        spec = PROP_TYPES.get(p.get("type"), PROP_TYPES["generic"])
        y = float(p.get("y", 0.5))
        gy = cls.char_ground(canvas, horizon, y)
        ch_h = cls.body_height(canvas, horizon, y, shot, 1.0)
        pw = ch_h * spec["w"] * float(p.get("w", 1.0) or 1.0)
        ph = ch_h * spec["h"]
        cx = cls.char_x(canvas, float(p.get("x", 0.5)))
        lift = ch_h * spec["lift"]
        top = gy - lift - ph
        left, right = cx - pw / 2, cx + pw / 2
        x0, y0, x1, y1 = left, max(top, 4), right, gy - lift
        width = 3 if annotated else 3
        fill = (233, 236, 240) if annotated else None
        stroke = (120, 126, 134) if annotated else (60, 62, 66)
        t = p.get("type")
        if t == "car":
            d.rounded_rectangle([x0, y0 + ph * 0.28, x1, y1], radius=ph * 0.12,
                                outline=stroke, width=width, fill=fill)
            d.rounded_rectangle([x0 + pw * 0.18, y0, x1 - pw * 0.18, y0 + ph * 0.36],
                                radius=ph * 0.1, outline=stroke, width=width)
            for wx in (x0 + pw * 0.2, x1 - pw * 0.2):
                r = ph * 0.13
                d.ellipse([wx - r, y1 - r, wx + r, y1 + r * 0.4], outline=stroke, width=width)
        elif t == "pillar":
            d.rectangle([x0, y0, x1, y1], outline=stroke, width=width, fill=fill)
            for i in range(1, 4):
                yy = y0 + ph * i / 4
                d.line([(x0, yy), (x1, yy)], fill=stroke, width=1)
        elif t == "door":
            d.rectangle([x0, y0, x1, y1], outline=stroke, width=width, fill=fill)
            d.ellipse([x1 - pw * 0.18, (y0 + y1) / 2 - 3, x1 - pw * 0.18 + 6, (y0 + y1) / 2 + 3],
                      fill=stroke)
        elif t == "window":
            d.rectangle([x0, y0, x1, y1], outline=stroke, width=width, fill=fill)
            d.line([(cx, y0), (cx, y1)], fill=stroke, width=1)
            d.line([(x0, (y0 + y1) / 2), (x1, (y0 + y1) / 2)], fill=stroke, width=1)
        elif t == "table":
            d.rectangle([x0, y0, x1, y0 + ph * 0.16], outline=stroke, width=width, fill=fill)
            d.line([(x0 + pw * 0.1, y0 + ph * 0.16), (x0 + pw * 0.1, y1)], fill=stroke, width=width)
            d.line([(x1 - pw * 0.1, y0 + ph * 0.16), (x1 - pw * 0.1, y1)], fill=stroke, width=width)
        elif t in ("chair",):
            d.line([(x0, y0), (x0, y1)], fill=stroke, width=width)
            d.line([(x0, y0 + ph * 0.45), (x1, y0 + ph * 0.5)], fill=stroke, width=width)
            d.line([(x1, y0 + ph * 0.5), (x1, y1)], fill=stroke, width=width)
        elif t == "sofa":
            d.rounded_rectangle([x0, y0 + ph * 0.3, x1, y1], radius=8,
                                outline=stroke, width=width, fill=fill)
            d.rounded_rectangle([x0, y0, x0 + pw * 0.12, y1], radius=6, outline=stroke, width=width)
            d.rounded_rectangle([x1 - pw * 0.12, y0, x1, y1], radius=6, outline=stroke, width=width)
        elif t == "bed":
            d.rectangle([x0, y0 + ph * 0.2, x1, y1], outline=stroke, width=width, fill=fill)
            d.rectangle([x0 + pw * 0.05, y0 + ph * 0.08, x0 + pw * 0.25, y0 + ph * 0.4],
                        outline=stroke, width=2)
        elif t == "tv":
            d.rounded_rectangle([x0, y0, x1, y0 + ph * 0.8], radius=4, outline=stroke, width=width)
            d.line([(cx, y0 + ph * 0.8), (cx, y1)], fill=stroke, width=width)
        elif t == "plant":
            r = pw * 0.5
            d.ellipse([cx - r, y0, cx + r, y0 + r * 1.5], outline=stroke, width=width, fill=fill)
            d.polygon([(cx - pw * 0.25, y0 + r * 1.2), (cx + pw * 0.25, y0 + r * 1.2),
                       (cx + pw * 0.18, y1), (cx - pw * 0.18, y1)], outline=stroke, width=width)
        elif t == "stairs":
            step_w = pw / 5
            for i in range(5):
                sx = x1 - step_w * (i + 1)
                sy = y1 - ph * (i + 1) / 5
                d.line([(sx, sy), (x1, sy)], fill=stroke, width=2)
                d.line([(sx, sy), (sx, y1)], fill=stroke, width=2)
        elif t == "wall":
            d.rectangle([x0, y0, x1, y1], outline=stroke, width=width, fill=fill)
        else:  # box / screen / counter / generic
            d.rectangle([x0, y0, x1, y1], outline=stroke, width=width, fill=fill)
            if t == "box":
                d.line([(x0, y0), (x1, y1)], fill=stroke, width=1)
                d.line([(x1, y0), (x0, y1)], fill=stroke, width=1)
        if annotated:
            d.text((cx - pw / 2, max(y0 - 16, 2)), str(p.get("name") or ""),
                   fill=(90, 96, 104), font=_f(13))
        # 地面接地阴影
        d.ellipse([cx - pw / 2, gy - 4, cx + pw / 2, gy + 4], fill=(210, 214, 220))

    # ── 走位箭头 ──
    @classmethod
    def _draw_motions(cls, d, canvas, horizon, shot, layout, annotated):
        chars = {c.get("name"): c for c in layout.get("characters") or []}
        palette = cls._palette(layout)
        for i, m in enumerate(layout.get("motions") or []):
            if m.get("char") not in chars:
                continue  # 未知角色的走位不画幽灵箭头
            color = palette.get(m.get("char"), (192, 57, 43, 255)) if annotated else (60, 62, 66, 255)
            fx, fy = m.get("from") or [0.3, 0.5]
            tx, ty = m.get("to") or [0.6, 0.5]
            f_pt = (cls.char_x(canvas, float(fx)), cls.char_ground(canvas, horizon, float(fy)))
            t_pt = (cls.char_x(canvas, float(tx)), cls.char_ground(canvas, horizon, float(ty)))
            cls._arrow(d, f_pt, t_pt, color, width=4)
            if annotated and m.get("label"):
                mx, my = (f_pt[0] + t_pt[0]) / 2, min(f_pt[1], t_pt[1]) - 14
                label = m["label"] if len(m["label"]) <= 12 else m["label"][:11] + "…"
                d.text((mx - len(label) * 7, my), label, fill=color[:3], font=_f(14))

    @staticmethod
    def _arrow(d, p0, p1, color, width=4):
        d.line([p0, p1], fill=color, width=width)
        ang = math.atan2(p1[1] - p0[1], p1[0] - p0[0])
        L = max(12, width * 4)
        for da in (math.radians(152), -math.radians(152)):
            d.line([p1, (p1[0] + L * math.cos(ang + da), p1[1] + L * math.sin(ang + da))],
                   fill=color, width=width)

    @classmethod
    def _palette(cls, layout):
        return {c.get("name"): _hex_rgba(CHAR_COLORS[i % len(CHAR_COLORS)])
                for i, c in enumerate(layout.get("characters") or [])}

    # ── 白模假人（单个）──
    @classmethod
    def _draw_character(cls, d, canvas, horizon, shot, palette, ch, annotated):
        J, bh, cx, gy, mirror = cls._joints_px(canvas, horizon, ch, shot)
        col = palette.get(ch.get("name"), (40, 40, 40, 255)) if annotated else (35, 36, 40, 255)
        stroke = col[:3] if annotated else (35, 36, 40)
        lw = max(3, int(bh * 0.022))
        front, back, side = cls._facing_view(ch.get("facing", 90))
        head = J["head"]
        r = max(6, bh * 0.075)

        # 接地阴影（帮助生图模型把脚放回地面）
        d.ellipse([cx - bh * 0.14, gy - bh * 0.02, cx + bh * 0.14, gy + bh * 0.02],
                  fill=(225, 228, 233, 160))

        def L(a, b):
            d.line([J[a], J[b]], fill=stroke, width=lw)

        # 躯干与四肢
        L("neck", "chest")
        L("chest", "pelvis")
        L("chest", "l_elbow"); L("l_elbow", "l_hand")
        L("chest", "r_elbow"); L("r_elbow", "r_hand")
        L("pelvis", "l_knee"); L("l_knee", "l_foot")
        L("pelvis", "r_knee"); L("r_knee", "r_foot")
        # 头
        d.ellipse([head[0] - r, head[1] - r, head[0] + r, head[1] + r],
                  outline=stroke, width=max(2, lw - 1))
        # 面部朝向标记
        er = r * 0.42
        if front:
            for ex in (-er, er):
                d.ellipse([head[0] + ex - r * 0.09, head[1] - r * 0.15 - r * 0.09,
                           head[0] + ex + r * 0.09, head[1] - r * 0.15 + r * 0.09], fill=stroke)
            d.arc([head[0] - er, head[1] + r * 0.05, head[0] + er, head[1] + r * 0.5],
                  20, 160, fill=stroke, width=max(2, lw - 2))
        elif side:
            nose = head[0] + mirror * r
            d.ellipse([nose - r * 0.12, head[1] - r * 0.12, nose + r * 0.12, head[1] + r * 0.12],
                      fill=stroke)
        # 背对镜头：无面部标记
        emo = (ch.get("emotion") or "").strip()
        if annotated:
            label = f'{ch.get("name")}' + (f'·{emo}' if emo else "") + f'·{POSE_LIBRARY.get(ch.get("pose"), {}).get("label", "")}'
            d.text((head[0] - r, head[1] - r - 22), label, fill=col[:3], font=_f(15))
        elif emo in ("哭", "痛哭", "悲伤"):
            d.line([head[0] - er * 0.6, head[1] + r * 0.3, head[0] - er * 0.6, head[1] + r * 0.75],
                   fill=stroke, width=2)
            d.line([head[0] + er * 0.6, head[1] + r * 0.3, head[0] + er * 0.6, head[1] + r * 0.75],
                   fill=stroke, width=2)

    @staticmethod
    def _draw_over_shoulder(d, canvas):
        W, H = canvas
        d.polygon([(0, H), (0, H * 0.42), (W * 0.16, H * 0.34), (W * 0.30, H * 0.5),
                   (W * 0.30, H)], fill=(70, 74, 80, 235))

    # ── 俯视走位图（仅标注版）──
    @classmethod
    def _draw_top_view(cls, d, canvas, layout):
        W, H = canvas
        iw = min(400, int(W * 0.58))
        ih = int(iw * 0.56)
        x1, y1 = W - 14, H - 14
        x0, y0 = x1 - iw, y1 - ih
        d.rounded_rectangle([x0, y0, x1, y1], radius=10, fill=(255, 255, 255, 242),
                            outline=(150, 156, 164), width=2)
        d.text((x0 + 10, y0 + 6), "俯视走位图 TOP-VIEW", fill=(90, 96, 104), font=_f(14))
        mx0, my0 = x0 + 14, y0 + 30
        mx1, my1 = x1 - 14, y1 - 34
        mw, mh = mx1 - mx0, my1 - my0
        # 网格
        for i in range(9):
            xx = mx0 + mw * i / 8
            d.line([(xx, my0), (xx, my1)], fill=(228, 231, 236), width=1)
        for j in range(5):
            yy = my0 + mh * j / 4
            d.line([(mx0, yy), (mx1, yy)], fill=(228, 231, 236), width=1)

        def P(xn, yn):
            return (mx0 + mw * max(0, min(1, float(xn))), my0 + mh * max(0, min(1, float(yn))))

        # 道具
        for p in (layout.get("scene") or {}).get("props") or []:
            px, py = P(p.get("x", 0.5), p.get("y", 0.5))
            w = max(6, mw * 0.06 * float(p.get("w", 1) or 1))
            d.rectangle([px - w, py - w * 0.5, px + w, py + w * 0.5],
                        outline=(130, 136, 144), width=1)
        # 镜头
        cam = layout.get("camera") or {}
        cpos = P(*(cam.get("pos") or [0.5, 1.1]))
        chars = layout.get("characters") or []
        target = next((c for c in chars if c.get("name") == cam.get("target")),
                      chars[0] if chars else None)
        if target:
            tpt = P(target.get("x", 0.4), target.get("y", 0.5))
            d.line([cpos, tpt], fill=(43, 108, 176, 130), width=2)
            ang = math.atan2(tpt[1] - cpos[1], tpt[0] - cpos[0])
        else:
            ang = math.radians(-90)
        half = math.radians(28)
        L1 = min(mw, mh) * 0.95
        pts = [cpos, (cpos[0] + L1 * math.cos(ang - half), cpos[1] + L1 * math.sin(ang - half)),
               (cpos[0] + L1 * math.cos(ang + half), cpos[1] + L1 * math.sin(ang + half))]
        d.polygon(pts, fill=(43, 108, 176, 36))
        d.line([pts[0], pts[1]], fill=(43, 108, 176), width=2)
        d.line([pts[0], pts[2]], fill=(43, 108, 176), width=2)
        d.rectangle([cpos[0] - 7, cpos[1] - 5, cpos[0] + 7, cpos[1] + 5], fill=(43, 108, 176))
        # 角色
        palette = cls._palette(layout)
        for c in chars:
            px, py = P(c.get("x", 0.4), c.get("y", 0.5))
            col = palette.get(c.get("name"), (40, 40, 40))
            r = 9
            d.ellipse([px - r, py - r, px + r, py + r], fill=col[:3])
            a = math.radians(float(c.get("facing", 90) or 90))
            d.polygon([(px + (r + 7) * math.cos(a), py + (r + 7) * math.sin(a)),
                       (px + (r - 2) * math.cos(a + 2.3), py + (r - 2) * math.sin(a + 2.3)),
                       (px + (r - 2) * math.cos(a - 2.3), py + (r - 2) * math.sin(a - 2.3))],
                      fill=col[:3])
            d.text((px - r, py + r + 1), str(c.get("name") or ""), fill=col[:3], font=_f(12))
        # 走位
        chars_map = {c.get("name"): c for c in chars}
        for m in layout.get("motions") or []:
            col = palette.get(m.get("char"), (192, 57, 43, 255))
            a = P(*(m.get("from") or [0.3, 0.5]))
            b = P(*(m.get("to") or [0.6, 0.5]))
            cls._arrow(d, a, b, col, width=3)
        d.text((x0 + 10, y1 - 24), "▣ 机位   ● 假人(朝向)   ⟶ 走位", fill=(120, 126, 134), font=_f(12))

    # ── 信息栏（仅标注版）──
    @classmethod
    def _draw_info(cls, d, canvas, layout):
        W, H = canvas
        cam = layout.get("camera") or {}
        shot = SHOT_SIZES.get(cam.get("shot_size"), SHOT_SIZES["wide"])
        angle = CAMERA_ANGLES.get(cam.get("angle"), CAMERA_ANGLES["eye"])
        move = CAMERA_MOVES.get(cam.get("move"), CAMERA_MOVES["static"])
        scene_name = (layout.get("scene") or {}).get("name") or ""
        line1 = f"🎬 导演台白模 · 分镜 #{layout.get('sb_id', '?')}  {scene_name}"
        line2 = f"景别 {shot['label']}({shot['en']}) · 机位 {angle['label']} · 运镜 {move['label']}"
        line3 = f"角色 {len(layout.get('characters') or [])} · 走位 {len(layout.get('motions') or [])} · 道具 {len((layout.get('scene') or {}).get('props') or [])}"
        lines = [line1, line2, line3]
        if layout.get("dialogue"):
            lines.append(f"台词：{layout['dialogue']}")
        if layout.get("_anim"):
            t = layout.get("_anim_t")
            lines.append(f"🎞 走位动画帧 t={t:.2f}" if isinstance(t, (int, float)) else "🎞 走位动画帧")
        fs = _f(16 if W >= 1000 else 14)
        wmax = max(d.textlength(t, font=fs) for t in lines)
        d.rounded_rectangle([10, 10, 10 + wmax + 26, 22 + len(lines) * 24], radius=8,
                            fill=(255, 255, 255, 235), outline=(200, 205, 212), width=1)
        for i, t in enumerate(lines):
            d.text((22, 18 + i * 24), t, fill=(52, 58, 66), font=fs)
        mark = "DIRECTOR PREVIZ · 导演台"
        fm = _f(13)
        d.text((W - d.textlength(mark, font=fm) - 14, H - 24), mark, fill=(165, 170, 178), font=fm)
        if layout.get("notes"):
            fn = _f(14)
            t = f"备注：{layout['notes']}"
            while t and d.textlength(t, font=fn) > W - 28:
                t = t[:-2] + "…" if len(t) > 2 else ""
            d.text((14, H - 26), t, fill=(120, 126, 134), font=fn)


def _hex_rgba(h: str, alpha: int = 255) -> tuple:
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4)) + (alpha,)
