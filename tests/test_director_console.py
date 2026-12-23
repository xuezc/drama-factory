# -*- coding: utf-8 -*-
"""导演台白模渲染回归测试（不依赖网络）：

    python tests/test_director_console.py

覆盖：布局校验/修复、18 式姿势渲染、clean/preview 双版本、画幅自适应、
坐标镜像数学（facing 镜像与朝向视图判断）。
"""
import copy
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from drama_factory.director_console import (CAMERA_ANGLES, CAMERA_MOVES, MOTION_POSE,
                                       MOTION_TYPES, POSE_LIBRARY, PROP_TYPES,
                                       SHOT_SIZES, PIPELINE_CAM_MAP,
                                       DirectorConsole, animatic_layouts,
                                       camera_variant, default_layout,
                                       pipeline_cam_angle, validate_layout)

OUT = ROOT / "tests" / "output"


def test_validate_layout():
    ok, issues, fixed = validate_layout({}, role_names=["甲"])
    assert not ok and fixed["camera"]["shot_size"] == "wide"
    ok, issues, fixed = validate_layout({
        "camera": {"shot_size": "tele", "angle": "x", "move": "y"},
        "scene": {"horizon_y": 9, "props": [{"name": "车", "type": "ufo", "x": 2, "y": -1}]},
        "characters": [{"name": "甲", "pose": "backflip", "facing": "oops", "x": 5}],
        "motions": [{"char": "不存在"}, {"char": "甲", "from": [0, 0], "to": [1, 1]}],
    }, role_names=["甲"])
    assert not ok, issues
    assert fixed["camera"]["shot_size"] == "wide" and fixed["camera"]["move"] == "static"
    assert fixed["scene"]["horizon_y"] == 0.75 and fixed["scene"]["props"][0]["type"] == "generic"
    assert fixed["characters"][0]["pose"] == "standing" and fixed["characters"][0]["x"] <= 0.97
    assert len(fixed["motions"]) == 1  # 非法角色的走位被剔除
    # 人数硬约束
    ok, issues, _ = validate_layout({"characters": []}, role_names=["甲", "乙"])
    assert not ok and any("无任何角色" in i for i in issues)
    print("✓ validate_layout 校验与修复")


def test_default_layout():
    sb = {"id": 1}
    assets = [{"id": 2, "name": "女主", "type": "role"},
              {"id": 3, "name": "客厅", "type": "scene"},
              {"id": 4, "name": "手机", "type": "tool"}]
    L = default_layout(sb, assets, ratio="9:16")
    assert L["canvas"] == {"w": 736, "h": 1304}
    assert len(L["characters"]) == 1 and L["characters"][0]["name"] == "女主"
    assert L["scene"]["props"][0]["type"] == "wall"
    print("✓ default_layout 默认站位与画幅自适应")


def test_geometry_mirror():
    canvas = (1312, 736)
    ch_r = {"x": 0.3, "y": 0.5, "facing": 90, "pose": "standing", "h": 1.0}
    ch_l = dict(ch_r, facing=200)
    Jr, bhr, *_ = DirectorConsole._joints_px(canvas, 0.42, ch_r, "medium")
    Jl, bhl, *_ = DirectorConsole._joints_px(canvas, 0.42, ch_l, "medium")
    # 镜像：右手 x 应分居躯干两侧
    assert Jr["r_hand"][0] > Jr["chest"][0] > Jr["l_hand"][0]
    assert Jl["r_hand"][0] < Jl["chest"][0] < Jl["l_hand"][0]
    assert math.isclose(bhr, bhl)
    # 朝向视图判断
    assert DirectorConsole._facing_view(90) == (True, False, False)   # 面向镜头
    assert DirectorConsole._facing_view(270) == (False, True, False)  # 背对
    assert DirectorConsole._facing_view(0) == (False, False, True)    # 侧面
    # 景别因子影响身高
    bh_wide = DirectorConsole.body_height(canvas, 0.42, 0.5, "wide")
    bh_cu = DirectorConsole.body_height(canvas, 0.42, 0.5, "closeup")
    assert bh_cu > bh_wide * 2
    print("✓ 几何镜像 / 朝向视图 / 景别因子")


def test_render_all_poses_and_ratio():
    for ratio, (w, h) in {"16:9": (1312, 736), "9:16": (736, 1304)}.items():
        chars = [{"name": f"p{i}", "x": 0.15 + 0.7 * i / 17, "y": 0.55,
                  "facing": 90, "pose": p, "emotion": "", "h": 1.0}
                 for i, p in enumerate(POSE_LIBRARY)]
        L = {"version": 2, "sb_id": 0,
             "camera": {"shot_size": "medium", "angle": "eye", "move": "static",
                        "target": None, "pos": [0.5, 1.1], "facing": -90},
             "scene": {"name": "t", "horizon_y": 0.4,
                       "props": [{"name": "车", "type": "car", "x": 0.7, "y": 0.6, "w": 1.0}]},
             "characters": chars,
             "motions": [{"char": "p0", "from": [0.1, 0.5], "to": [0.3, 0.55],
                          "type": "walk", "label": "t"}],
             "dialogue": "", "notes": "", "source": "test", "canvas": {"w": w, "h": h}}
        out_c = OUT / f"regress_clean_{ratio.replace(':', '')}.jpg"
        out_p = OUT / f"regress_preview_{ratio.replace(':', '')}.jpg"
        paths = DirectorConsole.render(L, out_clean=out_c, out_preview=out_p)
        for p in paths.values():
            assert Path(p).stat().st_size > 5000
    print("✓ 18 式姿势 × 双画幅 渲染成功（tests/output/regress_*.jpg）")


def test_enum_consistency():
    assert len(POSE_LIBRARY) == 18 and len(SHOT_SIZES) == 6
    assert set(POSE_LIBRARY) <= {"standing", "walking", "running", "sitting", "sitting_floor",
                                 "kneeling", "kneeling_crying", "pointing", "shouting", "waving",
                                 "thinking", "arms_crossed", "hands_up", "crouching", "fighting",
                                 "reaching", "lying", "falling"}
    for pose in POSE_LIBRARY.values():
        assert set(pose["joints"]) == {"head", "neck", "chest", "pelvis", "l_elbow", "l_hand",
                                       "r_elbow", "r_hand", "l_knee", "l_foot", "r_knee", "r_foot"}
    assert all(0 < v["factor"] < 3 for v in SHOT_SIZES.values())
    assert len(CAMERA_ANGLES) == 5 and len(CAMERA_MOVES) == 9
    assert len(MOTION_TYPES) == 7 and len(PROP_TYPES) == 16
    print("✓ 枚举库完整性（18 姿势/6 景别/5 机位/9 运镜/7 走位/16 道具）")


_BASE = {"version": 2, "sb_id": 0,
         "camera": {"shot_size": "medium", "angle": "eye", "move": "push",
                    "target": "甲", "pos": [0.5, 1.1], "facing": -90},
         "scene": {"name": "t", "horizon_y": 0.42,
                   "props": [{"name": "近柱", "type": "pillar", "x": 0.3, "y": 0.9, "w": 1.0}]},
         "characters": [{"name": "甲", "x": 0.3, "y": 0.2, "facing": 90,
                         "pose": "standing", "emotion": "", "h": 1.0}],
         "motions": [{"char": "甲", "from": [0.3, 0.2], "to": [0.6, 0.6],
                      "type": "walk", "label": "走近"}],
         "dialogue": "", "notes": "", "source": "test"}


def test_depth_sort_and_variants():
    # 机位卡 ↔ 管线机位互认
    assert pipeline_cam_angle({"camera": {"shot_size": "wide", "angle": "eye"}}) == "wide"
    assert pipeline_cam_angle({"camera": {"shot_size": "extreme_closeup", "angle": "eye"}}) == "closeup"
    assert pipeline_cam_angle({"camera": {"shot_size": "closeup", "angle": "low"}}) == "low_angle"
    assert pipeline_cam_angle({"camera": {"shot_size": "over_shoulder", "angle": "eye"}}) == "over_shoulder"
    assert pipeline_cam_angle({}) is None
    assert set(PIPELINE_CAM_MAP) == {"wide", "medium", "closeup", "over_shoulder", "low_angle", "high_angle"}
    # 变体：camera 覆盖、站位/姿势/走位不动
    import copy
    v = camera_variant(_BASE, "high_angle")
    assert v["camera"]["shot_size"] == "wide" and v["camera"]["angle"] == "high"
    assert v["characters"] == _BASE["characters"] and v["motions"] == _BASE["motions"]
    assert _BASE["camera"]["shot_size"] == "medium"  # 原布局不被污染
    try:
        camera_variant(_BASE, "drone")
        raise AssertionError("非法机位应抛 ValueError")
    except ValueError:
        pass
    # 每个管线机位变体都可渲染
    for angle in PIPELINE_CAM_MAP:
        p = DirectorConsole.render(camera_variant(_BASE, angle), out_clean=OUT / f"variant_{angle}.jpg")
        assert Path(p["clean"]).stat().st_size > 5000
    print("✓ 机位卡↔管线机位互认 + 6 机位专属白模渲染")


def test_animatic():
    L = dict(_BASE, canvas={"w": 1312, "h": 736})
    frames = animatic_layouts(L, seconds=4, fps=4)
    assert 14 <= len(frames) <= 20
    c0, c1 = frames[0]["characters"][0], frames[-1]["characters"][0]
    assert (c0["x"], c0["y"]) == (0.3, 0.2) and c0["pose"] == "standing"   # t=0 定格=原姿势
    assert (c1["x"], c1["y"]) == (0.6, 0.6) and c1["pose"] == "standing"   # t=1 到达终点
    mid = frames[len(frames) // 2]["characters"][0]
    assert mid["pose"] == MOTION_POSE["walk"] == "walking"
    assert 0.3 < mid["x"] < 0.6 and 0.2 < mid["y"] < 0.6                    # 中途在两点之间
    assert frames[0].get("_anim") and "_anim_t" in frames[0]
    # GIF 落盘
    r = DirectorConsole.render_animatic(L, out_gif=OUT / "regress_anim.gif", seconds=4)
    assert r["frames"] == len(frames) and Path(r["gif"]).stat().st_size > 20000
    # 多段走位顺序切片 + 不同角色并行
    L2 = copy.deepcopy(L)
    L2["characters"].append({"name": "乙", "x": 0.8, "y": 0.5, "facing": 180,
                             "pose": "standing", "emotion": "", "h": 1.0})
    L2["motions"].append({"char": "乙", "from": [0.8, 0.5], "to": [0.5, 0.5],
                          "type": "run", "label": "跑来"})
    f2 = animatic_layouts(L2, seconds=4)
    a, b = f2[8]["characters"]
    (ca, cb) = (a, b) if a["name"] == "甲" else (b, a)
    assert ca["pose"] == "walking" and cb["pose"] == "running"  # 并行进行中
    print("✓ 走位动画：时间轴/姿势切换/多角色并行/GIF 落盘")


def test_multi_motion_camera_depth():
    # 同角色两段走位：t=0 必须定格在关键帧位置（此前会被末段 from 覆盖成"瞬移"）
    L = copy.deepcopy(dict(_BASE, canvas={"w": 1312, "h": 736}))
    L["characters"][0]["x"], L["characters"][0]["y"] = 0.2, 0.3
    L["motions"] = [
        {"char": "甲", "from": [0.2, 0.3], "to": [0.4, 0.4], "type": "walk", "label": "先走"},
        {"char": "甲", "from": [0.4, 0.4], "to": [0.7, 0.7], "type": "run", "label": "再跑"},
    ]
    fr = animatic_layouts(L, seconds=4, fps=4)
    c0 = fr[0]["characters"][0]
    assert (c0["x"], c0["y"]) == (0.2, 0.3) and c0["pose"] == "standing"   # t=0 定格=关键帧
    cA = fr[len(fr) // 4]["characters"][0]      # 第一段进行中
    assert cA["pose"] == "walking" and 0.2 < cA["x"] < 0.4
    cB = fr[len(fr) * 3 // 4]["characters"][0]  # 第二段进行中（逐段接管）
    assert cB["pose"] == "running" and 0.4 < cB["x"] < 0.7
    c1 = fr[-1]["characters"][0]
    assert (c1["x"], c1["y"]) == (0.7, 0.7) and c1["pose"] == "standing"   # 位移类到达站定
    # 景深排序键：y=0 是合法"最远端"，不得被兜底折叠成 0.5
    assert DirectorConsole._depth_key({"y": 0}) == 0.0 and DirectorConsole._depth_key({}) == 0.5
    assert DirectorConsole._depth_key({"y": None}) == 0.5 and DirectorConsole._depth_key({"y": "abc"}) == 0.5
    L2 = copy.deepcopy(L)
    L2["motions"][1]["to"] = [0.7, 0.0]
    f2 = animatic_layouts(L2, seconds=4)
    assert f2[-1]["characters"][0]["y"] == 0.0   # 走位终点 y=0 原样保留
    # 运镜视窗：push 逐帧推近、pan_left 窗口左移；全部运镜的窗口恒在画布内
    assert DirectorConsole._CAM_VIEW["push"](0.0)[0] > DirectorConsole._CAM_VIEW["push"](1.0)[0]
    assert math.isclose(DirectorConsole._CAM_VIEW["push"](1.0)[0], 0.78)
    assert DirectorConsole._CAM_VIEW["pan_left"](0.0)[1] > DirectorConsole._CAM_VIEW["pan_left"](1.0)[1]
    for mv in DirectorConsole._CAM_VIEW:
        for p in (0.0, 0.25, 0.5, 0.75, 1.0):
            s, cx, cy = DirectorConsole._CAM_VIEW[mv](p)
            assert s / 2 - 1e-9 <= cx <= 1 - s / 2 + 1e-9, (mv, p, "cx 越界")
            assert s / 2 - 1e-9 <= cy <= 1 - s / 2 + 1e-9, (mv, p, "cy 越界")
    # 运镜 GIF：视窗尺寸统一（0.78×白模画布）、帧数不变、原子落盘
    Lm = dict(_BASE, canvas={"w": 1312, "h": 736})
    Lm["camera"] = dict(_BASE["camera"], move="pan_left")
    r = DirectorConsole.render_animatic(Lm, out_gif=OUT / "regress_anim_pan.gif", seconds=4)
    assert r["frames"] == 17 and Path(r["gif"]).stat().st_size > 15000
    from PIL import Image
    with Image.open(r["gif"]) as g:
        assert g.size == (max(240, int(max(360, int(1312 * 0.72)) * 0.78)),
                          max(240, int(max(360, int(736 * 0.72)) * 0.78)))
    print("✓ 多段走位定格 / y=0 景深 / 运镜视窗 GIF")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    test_validate_layout()
    test_default_layout()
    test_geometry_mirror()
    test_render_all_poses_and_ratio()
    test_enum_consistency()
    test_depth_sort_and_variants()
    test_animatic()
    test_multi_motion_camera_depth()
    print("\n全部通过 ✅")
