# -*- coding: utf-8 -*-
"""Drama Factory 漫剧自动制作工厂服务（可操作工作台版）。

仅使用 Python 标准库 + 本框架 drama_factory 包，无新增依赖：
    python dashboard/server.py [--port 8899]

提供：
- GET  /                     看板页面（dashboard/index.html）
- GET  /files/<相对路径>     项目内静态资源（图片/视频，带路径穿越防护）
- GET  /api/projects         项目列表
- GET  /api/state?pid=N      项目全流程状态快照（阶段进度/资产/分镜/视频/成片）
- GET  /api/log?pid=N&tail=N 最近日志（正在运行的管线输出优先，否则取最新日志文件）
- GET  /api/options          画风/题材/画幅可选项（扫描 prompts/skills 目录）
- POST /api/create           由剧本原文创建新项目 {name, intro, novel, art_style, story_style, ratio}
- POST /api/run              启动子进程流水线（mode=pipeline 仅生成管线 / mode=content 剧本+制作 Agent；
                             支持 steps 顺序串联：content → pipeline）
- GET  /api/run              当前运行状态
- POST /api/run/stop         终止当前运行（后续步骤不再继续）
- POST /api/storyboard/update   修改分镜 {pid, sb_id, prompt?, video_desc?, duration?}
- POST /api/video_prompt/update 修改视频提示词 {pid, sb_id, prompt}
- POST /api/storyboard/redo  重做分镜 {pid, sb_ids[], scope: keyframe|video|all}
                             （删除对应产物文件与清单条目，重跑对应阶段即只重做这些分镜）

前端每 2 秒轮询 /api/state 与 /api/log 实现实时刷新；所有数据来自
projects/{pid}/ 下落盘的 JSON 与产物文件，管线跑动时页面自动跟进。
"""
import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

STAGES = ["assets", "storyboard", "prompts", "video", "render", "subtitles"]
STAGE_LABELS = {
    "assets": "① 资产设定",
    "storyboard": "② 分镜关键帧",
    "prompts": "③ 视频提示词",
    "video": "④ 视频生成",
    "render": "⑤ 渲染成片",
    "subtitles": "⑥ 字幕成片",
}
STAGE_OF_SCOPE = {"keyframe": ["storyboard"], "video": ["video", "render", "subtitles"], "all": ["storyboard", "prompts", "video", "render", "subtitles"]}

# ---------------------------------------------------------------- 运行控制
_run_lock = threading.Lock()
_run = {"proc": None, "pid": None, "started_at": None, "returncode": None,
        "cmd": None, "step": None, "steps": [], "mode": None,
        "lines": deque(maxlen=4000)}


def _reader_thread(proc):
    try:
        for raw in iter(proc.stdout.readline, ""):
            if not raw:
                break
            with _run_lock:
                _run["lines"].append(raw.rstrip("\r\n"))
                try:  # 同步落盘，服务重启后仍可回看
                    with open(DASHBOARD_DIR / "run_live.log", "a", encoding="utf-8", errors="replace") as f:
                        f.write(raw)
                except OSError:
                    pass
    finally:
        proc.wait()
        nxt = None
        with _run_lock:
            _run["returncode"] = proc.returncode
            if _run["steps"] and proc.returncode == 0:
                nxt = _run["steps"].pop(0)
            if nxt is None:
                _run["lines"].append(f"[dashboard] 全部步骤结束，最后退出码={proc.returncode}")
                _run["proc"] = proc  # 保留句柄供 poll
                return
        _launch(nxt)  # 串行执行下一步


def _launch(step):
    """step: {"name": 步骤名, "cmd": [ ... ]}，调用方需已持有 _run_lock 或在启动线程中"""
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(step["cmd"], cwd=str(ROOT), stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", env=env)
    with _run_lock:
        _run["proc"] = proc
        _run["cmd"] = step["cmd"]
        _run["step"] = step["name"]
        _run["lines"].append(f"[dashboard] ▶ 开始步骤「{step['name']}」: {' '.join(step['cmd'])}")
    threading.Thread(target=_reader_thread, args=(proc,), daemon=True).start()


def start_run(payload):
    pid = str(payload.get("pid", "")).strip()
    if not pid.isdigit():
        return {"ok": False, "error": "缺少有效的项目 pid"}
    mode = payload.get("mode", "pipeline")
    steps = []

    def pipeline_cmd(stages, p=None):
        stages = [s for s in (stages or STAGES) if s in STAGES] or STAGES
        cmd = [sys.executable, str(ROOT / "scripts" / "pipeline_master_run.py"),
               "--project_id", str(p or pid)]
        for s in stages:
            cmd += ["--stage", s]
        cmd += ["--concurrency", str(payload.get("concurrency", 1)),
                "--cameras", str(payload.get("cameras", 1)),
                "--review-rounds", str(payload.get("review_rounds", 2))]
        cmd.append("--chain" if payload.get("chain", True) else "--no-chain")
        return {"name": f"生成管线（{'/'.join(stages)}）", "cmd": cmd}

    if mode == "content":
        flags = []
        if payload.get("do_script", True):
            flags.append("--script")
        if payload.get("do_production", True):
            flags.append("--production")
        if not flags:
            return {"ok": False, "error": "content 模式需要至少勾选 剧本/制作 之一"}
        if payload.get("force_content"):
            flags += ["--force-script", "--force-production"]
        cmd = [sys.executable, str(DASHBOARD_DIR / "content_run.py"), "--project_id", pid]
        if payload.get("script_instruction"):
            cmd += ["--script-instruction", payload["script_instruction"]]
        if payload.get("production_instruction"):
            cmd += ["--production-instruction", payload["production_instruction"]]
        cmd += flags
        steps.append({"name": "内容流水线（剧本+制作 Agent）", "cmd": cmd})
        then_stages = payload.get("then_pipeline")
        if then_stages is None:
            then_stages = STAGES  # 内容完成后默认自动接全量生成管线
        if then_stages:
            steps.append(pipeline_cmd(then_stages))
    else:
        steps.append(pipeline_cmd(payload.get("stages")))

    with _run_lock:
        if _run["proc"] and _run["proc"].poll() is None:
            return {"ok": False, "error": "已有任务在运行中（项目 %s · %s），请先停止" % (_run["pid"], _run["step"])}
        _run.update({"pid": pid, "started_at": time.time(), "returncode": None,
                     "steps": steps[1:], "mode": mode})
        _run["lines"].clear()
        _run["lines"].append(f"[dashboard] 任务开始：项目 #{pid}，共 {len(steps)} 个步骤")
    _launch(steps[0])
    return {"ok": True, "steps": [s["name"] for s in steps]}


def run_status():
    with _run_lock:
        proc = _run["proc"]
        running = bool(proc and proc.poll() is None)
        return {"running": running, "pid": _run["pid"], "step": _run["step"],
                "pending_steps": list(_run["steps"]),
                "returncode": _run["returncode"], "started_at": _run["started_at"],
                "mode": _run["mode"], "cmd": _run["cmd"],
                "tail": list(_run["lines"])[-80:]}

# ---------------------------------------------------------------- 数据聚合


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    tmp.replace(path)


def _mtime(path):
    try:
        return int(os.path.getmtime(path))
    except OSError:
        return 0


def _resolve_rel(path_str):
    """把 JSON 里存的路径解析为 ROOT 相对路径；指向其他目录（如迁移前原目录）的
    绝对路径按最后一段 projects/ 重映射到本副本，找不到对应文件时返回 None"""
    if not path_str:
        return None
    p = Path(str(path_str).replace("\\", "/"))
    rel = None
    if p.is_absolute():
        try:
            rel = p.resolve().relative_to(ROOT)
        except (ValueError, OSError):
            parts = p.parts
            if "projects" in parts:  # 迁移前原目录的绝对路径 → 重映射到本副本
                i = len(parts) - 1 - parts[::-1].index("projects")
                rel = Path(*parts[i:])
    else:
        rel = Path(*[seg for seg in p.parts if seg not in ("..", ".")])
    if rel is None:
        return None
    rel = Path(*[seg for seg in rel.parts if seg not in ("..", ".")])
    if (ROOT / rel).exists():
        return rel
    # 尝试从根工作区父级路径补充查找
    parent_file = ROOT.parent.parent / rel
    if parent_file.exists():
        # 如果父级有而本副本没有，自动做一次同步
        try:
            target = ROOT / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            import shutil
            shutil.copy2(parent_file, target)
            return rel
        except Exception:
            pass
    return None


def _url(path_str):
    """JSON 里存的路径（可能带反斜杠/绝对路径）→ /files/ 相对 URL + 时间戳防缓存"""
    rel = _resolve_rel(path_str)
    if rel is None:
        return None
    return "/files/%s?v=%d" % (str(rel).replace("\\", "/"), _mtime(ROOT / rel))


def _file_info(path_str):
    rel = _resolve_rel(path_str)
    if rel is None:
        return None
    p = ROOT / rel
    return {"size": p.stat().st_size, "mtime": _mtime(p), "url": _url(str(p))}


def get_topic_registry():
    path = ROOT / "TOPIC_REGISTRY.json"
    if path.exists():
        return _read_json(path) or []
    return []

def discover_projects():
    out = []
    reg = get_topic_registry()
    topic_list = reg.get("topics", []) if isinstance(reg, dict) else (reg if isinstance(reg, list) else [])
    topics = {}
    for t in topic_list:
        pid = t.get("project_id") or t.get("id")
        if pid:
            topics[int(pid)] = t
            topics[str(pid)] = t
    seen_pids = set()
    candidate_dirs = [ROOT / "projects", ROOT.parent.parent / "projects"]
    project_files = []
    for cdir in candidate_dirs:
        if cdir.exists():
            for d in cdir.glob("*/project/project.json"):
                pid = d.parts[-3]
                if pid not in seen_pids:
                    seen_pids.add(pid)
                    project_files.append((int(pid) if pid.isdigit() else 0, pid, d))
    for _, pid, d in sorted(project_files, key=lambda x: x[0]):
        conf = _read_json(d) or {}
        topic_info = topics.get(int(pid)) or topics.get(pid) or {}
        out.append({"id": pid, "name": conf.get("name", pid),
                    "type": conf.get("type", ""), "intro": conf.get("intro", ""),
                    "art_style": conf.get("art_style", ""),
                    "story_style": conf.get("story_style", ""),
                    "video_ratio": conf.get("video_ratio", ""),
                    "theme": topic_info.get("theme", ""),
                    "core_conflict": topic_info.get("core_conflict", ""),
                    "protagonist_gender": topic_info.get("protagonist_gender", ""),
                    "counterattack_highlight": topic_info.get("counterattack_highlight", ""),
                    "keywords": topic_info.get("keywords", [])})
    return out


def _parse_ids(raw):
    """associate_assets_ids 形如 "[73, 77]" 的字符串 → [73, 77]"""
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return [int(x) for x in v] if isinstance(v, list) else []
    except (ValueError, TypeError):
        return [int(x) for x in re.findall(r"\d+", str(raw))]


def build_state(pid):
    base = ROOT / "projects" / str(pid)
    conf = _read_json(base / "project" / "project.json") or {}
    assets = _read_json(base / "assets" / "assets.json") or []
    storyboards = _read_json(base / "storyboard" / "storyboard.json") or []
    video_prompts = _read_json(base / "video_prompts.json") or {}
    manifest = _read_json(base / "video_manifest.json") or {}
    videos = _read_json(base / "video" / "videos.json") or []

    asset_list = []
    for a in assets:
        asset_list.append({
            "id": a.get("id"), "name": a.get("name"), "type": a.get("type"),
            "describe": (a.get("describe") or "")[:200],
            "image": _url(a.get("image_path")),
            "master_image": _url(a.get("master_image_path")),
            "prompt": a.get("prompt"),
        })
    asset_img_count = sum(1 for a in asset_list if a["image"])

    sb_list = []
    for s in storyboards:
        sb_id = str(s.get("id"))
        vid_path = manifest.get(sb_id)
        video = _file_info(vid_path) if vid_path else None
        sb_list.append({
            "id": s.get("id"),
            "track": s.get("track") or s.get("scene_id") or "",
            "duration": s.get("duration"),
            "state": s.get("state"),
            "action_group": s.get("action_group"),
            "camera_angle": s.get("camera_angle"),
            "has_prompt": bool(s.get("prompt")),
            "video_desc": s.get("video_desc"),
            "prompt": s.get("prompt"),
            "reason": s.get("reason"),
            "image": _url(s.get("image_path")),
            "director_draft": _url(s.get("director_draft_path")),
            "director_draft_path": s.get("director_draft_path"),
            "director_preview": (lambda p: _url(str(p)) if p is not None and p.exists() else None)(
                base / "assets" / "storyboard" / f"{s.get('id')}_director_preview.jpg"),
            "end_frame": _url(s.get("end_frame_path")),
            "video": video,
            "video_prompt": video_prompts.get(sb_id),
            "asset_ids": _parse_ids(s.get("associate_assets_ids")),
        })
    sb_total = len(sb_list)
    sb_img_count = sum(1 for s in sb_list if s["image"])
    sb_prompt_count = sum(1 for s in sb_list if s["has_prompt"])
    sb_video_count = sum(1 for s in sb_list if s["video"])

    prompts_count = len(video_prompts)
    final = None
    for f in base.glob("*_完整成片.mp4"):
        final = _file_info(str(f))
        if final:
            final["name"] = f.name
        break
    sub_final = None
    for f in base.glob("*_完整成片_字幕版.mp4"):
        sub_final = _file_info(str(f))
        if sub_final:
            sub_final["name"] = f.name
        break

    # 成片新鲜度：分镜视频里有比成片新的（补跑/重做中）→ 成片视为未完成，避免「还在跑却显示已完成」
    clip_mtime_max = 0
    for v in manifest.values():
        rel = _resolve_rel(v)
        if rel:
            clip_mtime_max = max(clip_mtime_max, _mtime(ROOT / rel))
    final_mtime = final["mtime"] if final else 0
    render_valid = bool(final) and final_mtime >= clip_mtime_max
    sub_valid = bool(sub_final) and (sub_final["mtime"] >= max(final_mtime, clip_mtime_max))
    if final:
        final["stale"] = not render_valid
    if sub_final:
        sub_final["stale"] = not sub_valid
    render_done = 1 if render_valid else 0
    sub_done = 1 if sub_valid else 0

    def stage(done, total):
        if total <= 0:
            return {"done": 0, "total": 0, "pct": 0, "status": "empty"}
        return {"done": done, "total": total,
                "pct": round(done * 100 / total),
                "status": "done" if done >= total else ("running" if done > 0 else "pending")}

    stages = {
        "assets": stage(asset_img_count, len(asset_list)),
        "storyboard": stage(sb_img_count, sb_total),
        "prompts": stage(prompts_count, sb_total),
        "video": stage(sb_video_count, sb_total),
        "render": stage(render_done, 1),
        "subtitles": stage(sub_done, 1),
    }
    weights_total = sum(st["total"] for st in stages.values())
    weights_done = sum(st["done"] for st in stages.values())
    overall = round(weights_done * 100 / weights_total) if weights_total else 0

    current = None
    for key in STAGES:
        if stages[key]["status"] in ("running", "pending"):
            current = key
            break
    if current is None and sb_total:
        current = "render"

    chapters = _read_json(base / "novel" / "novel.json") or []
    scripts = _read_json(base / "script" / "scripts.json") or []

    return {"id": str(pid), "config": conf, "stages": stages,
            "stage_labels": STAGE_LABELS, "current_stage": current,
            "overall": overall, "now": int(time.time()),
            "content": {"chapters": len(chapters), "scripts": len(scripts),
                        "script_names": [s.get("name") for s in scripts][:20],
                        "scripts_detail": [{"id": s.get("id"), "name": s.get("name"),
                                            "content": s.get("content") or ""} for s in scripts],
                        "novel": sorted([{"index": r.get("chapter_index"), "title": r.get("chapter"),
                                          "preview": (r.get("chapter_data") or "")[:400]}
                                         for r in chapters], key=lambda x: x["index"] or 0)},
            "assets": asset_list,
            "storyboards": sorted(sb_list, key=lambda s: s["id"] or 0),
            "video_records": len(videos),
            "final_video": final,
            "subtitle_final": sub_final}


def latest_log(pid, tail=120, offset=0):
    """运行中的管线实时输出优先（支持 offset 增量拉取），否则取最新日志文件尾部"""
    with _run_lock:
        running = bool(_run["proc"] and _run["proc"].poll() is None)
        if running:
            buf = list(_run["lines"])
            return {"source": "运行中：%s（项目 %s）" % (_run["step"], _run["pid"]),
                    "live": True, "total": len(buf),
                    "lines": buf[offset:] if offset < len(buf) else []}
    proj_logs = [c for c in (ROOT / "projects" / str(pid)).glob("*.log") if c.exists()] if pid else []
    root_logs = [c for c in list(ROOT.glob("output_pipeline_*.log")) + [DASHBOARD_DIR / "run_live.log"] if c.exists()]
    candidates = proj_logs or root_logs  # 指定项目时项目自身日志优先，避免串台
    if not candidates:
        return {"source": "", "live": False, "total": 0, "lines": []}
    newest = max(candidates, key=lambda c: c.stat().st_mtime)
    try:
        with open(newest, encoding="utf-8", errors="replace") as f:
            lines = deque(f, maxlen=tail)
        return {"source": newest.name, "live": False, "total": len(lines), "lines": list(lines)}
    except OSError:
        return {"source": newest.name, "live": False, "total": 0, "lines": []}

# ---------------------------------------------------------------- 操作：创建 / 编辑 / 重做


def _project_store():
    from drama_factory.project_files import ProjectFileStore
    return ProjectFileStore(str(ROOT / "projects"))


def create_project(payload):
    name = (payload.get("name") or "").strip() or "未命名项目"
    novel = (payload.get("novel") or "").strip()
    if not novel:
        return {"ok": False, "error": "请输入剧本/小说原文"}
    files = _project_store()
    existing = files.all_project_ids()
    pid = (existing[-1] + 1) if existing else 1
    # 模型配置沿用最近一个项目的配置（用户可能改过渠道/模式），没有则用默认值
    prev = {}
    if existing:
        prev = files.project(existing[-1]) or {}
    row = {
        "id": pid, "name": name,
        "type": (payload.get("type") or payload.get("story_style") or "").strip() or "未知",
        "intro": (payload.get("intro") or "").strip() or novel[:120],
        "art_style": payload.get("art_style") or "2D_chinese_guofeng",
        "story_style": payload.get("story_style") or "Comedy_humor",
        "video_ratio": payload.get("ratio") or "16:9",
        "image_model": prev.get("image_model") or "agnes-image-2.5-flash",
        "video_model": prev.get("video_model") or "agnes-video-2.5-flash",
        "video_mode": prev.get("video_mode") or '["imageReference:3"]',
    }
    files.save_project(pid, row)
    # 导入小说（与 Workspace.import_novel 相同的切章规则）
    parts = re.split(r"(第[0-9零一二三四五六七八九十百千]+章[^\n]*)", novel)
    chapters = []
    if parts[0].strip():
        chapters.append(("第0章 序", parts[0]))
    for i in range(1, len(parts) - 1, 2):
        chapters.append((parts[i].strip(), parts[i + 1]))
    rows = [{"chapter_index": i + 1, "chapter": t, "chapter_data": b.strip(),
             "event": None, "event_state": None} for i, (t, b) in enumerate(chapters)]
    files.save_novel(pid, rows)
    return {"ok": True, "pid": pid, "chapters": len(rows)}


def get_options():
    def subdirs(rel):
        p = ROOT / rel
        return sorted(d.name for d in p.iterdir() if d.is_dir() and not d.name.startswith(".")) if p.exists() else []
    return {"art_styles": subdirs("prompts/skills/art_skills"),
            "story_styles": subdirs("prompts/skills/story_skills"),
            "ratios": ["16:9", "9:16", "1:1", "4:3"]}


def update_storyboard(payload):
    pid, sb_id = payload.get("pid"), payload.get("sb_id")
    if not (str(pid).isdigit() and str(sb_id).isdigit()):
        return {"ok": False, "error": "pid / sb_id 无效"}
    path = ROOT / "projects" / str(pid) / "storyboard" / "storyboard.json"
    sbs = _read_json(path) or []
    hit = None
    for s in sbs:
        if str(s.get("id")) == str(sb_id):
            hit = s
            break
    if hit is None:
        return {"ok": False, "error": f"分镜 {sb_id} 不存在"}
    changed = []
    for field in ("prompt", "video_desc", "duration"):
        if field in payload and payload[field] is not None:
            hit[field] = payload[field]
            changed.append(field)
    if not changed:
        return {"ok": False, "error": "没有要修改的字段（prompt / video_desc / duration）"}
    _write_json(path, sbs)
    return {"ok": True, "changed": changed}


def _build_media(pid: int):
    """构造真实的工作区 + 媒体管线（导演台 LLM 排版/白模渲染用）。"""
    from drama_factory.agnes import AgnesClient
    from drama_factory.config import load_agnes_config
    from drama_factory.media import MediaPipeline
    from drama_factory.workspace import Workspace
    conf = load_agnes_config()
    client = AgnesClient(conf)
    ws = Workspace(conf["settings"], client, project_id=int(pid))
    log = lambda msg: print(f"[director] {msg}", flush=True)  # noqa: E731
    return MediaPipeline(ws, client, conf["settings"], log=log)


def director_state(pid, sb_id: int):
    """单分镜导演台数据：布局 JSON + 白模图 URL + 走位动画 URL。"""
    media = _build_media(pid)
    layout = media.load_director_layout(sb_id)
    paths = media._director_paths(sb_id)
    has_clean = paths["clean"].exists() and paths["clean"].stat().st_size > 1000
    if layout and not has_clean:  # 布局在而图缺失（历史数据/手动删除）→ 自动补渲
        try:
            media.render_director_layout(sb_id, layout=layout)
            has_clean = True
        except Exception as e:
            return {"ok": False, "error": f"白模渲染失败: {e}", "layout": layout}
    anim = paths["clean"].parent / f"{sb_id}_director_anim.gif"
    return {"ok": True, "sb_id": int(sb_id), "layout": layout,
            "has_layout": bool(layout),
            "clean": _url(str(paths["clean"])) if has_clean else None,
            "preview": _url(str(paths["preview"])) if paths["preview"].exists() else None,
            "anim": _url(str(anim)) if anim.exists() else None,
            "layout_path": (lambda p: str(p.relative_to(ROOT)) if p.is_relative_to(ROOT) else str(p))(
                Path(paths["layout"]).resolve()) if paths["layout"].exists() else None}


def director_animatic(payload_pid_qs: int, sb_id: int, force: bool = False):
    """走位动画 GIF（layout 变更后自动重渲，否则走 mtime 缓存）。"""
    try:
        media = _build_media(int(payload_pid_qs))
        r = media.render_director_animatic(int(sb_id), force=force)
        if not r.get("gif"):
            return {"ok": False, "error": r.get("reason") or "无法渲染动画"}
        return {"ok": True, "url": _url(r["gif"]), "frames": r.get("frames"),
                "cached": bool(r.get("cached"))}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def director_library():
    """姿势/机位/道具枚举库（前端编辑器与 LLM 共用同一份定义）。"""
    from drama_factory.director_console import (CAMERA_ANGLES, CAMERA_MOVES, MOTION_TYPES,
                                           POSE_LIBRARY, PROP_TYPES, SHOT_SIZES)
    return {"ok": True,
            "poses": {k: {"label": v["label"], "joints": v["joints"]}
                      for k, v in POSE_LIBRARY.items()},
            "shot_sizes": SHOT_SIZES, "camera_angles": CAMERA_ANGLES,
            "camera_moves": CAMERA_MOVES, "motion_types": MOTION_TYPES,
            "prop_types": PROP_TYPES}


def director_save_layout(payload):
    pid, sb_id = payload.get("pid"), payload.get("sb_id")
    if not str(pid).isdigit() or not str(sb_id).isdigit():
        return {"ok": False, "error": "pid 或 sb_id 无效"}
    layout = payload.get("layout")
    if not isinstance(layout, dict):
        return {"ok": False, "error": "缺少 layout JSON"}
    media = _build_media(pid)
    try:
        ok, issues, fixed = media.save_director_layout(int(sb_id), layout, source="manual")
        rendered = media.render_director_layout(int(sb_id), layout=fixed, force=True)
        return {"ok": True, "issues": issues, "layout": fixed,
                "clean": _url(rendered["clean"]), "preview": _url(rendered["preview"])}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def director_auto(payload):
    """AI 自动排版：单镜或批量补齐白模布局并渲染。

    {pid, sb_id} 单镜；{pid, sb_ids: [] 或 missing_only: true} 批量（串行+小并发，
    每镜一次 LLM 文本调用）。"""
    pid = payload.get("pid")
    if not str(pid).isdigit():
        return {"ok": False, "error": "pid 无效"}
    media = _build_media(pid)
    sbs = media.ws.list_storyboards(int(pid))
    sb_ids = payload.get("sb_ids")
    if payload.get("missing_only"):
        sb_ids = [s["id"] for s in sbs
                  if not (s.get("director_draft_path")
                          and (ROOT / str(pid) / "assets" / "storyboard" / f"{s['id']}_director_draft.jpg").exists())]
    elif not sb_ids and payload.get("sb_id"):
        sb_ids = [int(payload["sb_id"])]
    if not sb_ids:
        return {"ok": False, "error": "未指定 sb_id / sb_ids，且没有缺失白模的分镜"}
    sb_ids = [int(i) for i in sb_ids]
    valid = {s["id"] for s in sbs}
    sb_ids = [i for i in sb_ids if i in valid]
    results = []
    for sid in sb_ids:
        try:
            media.build_director_layout(sid, force=bool(payload.get("force")))
            r = media.render_director_layout(sid, force=True)
            results.append({"sb_id": sid, "ok": True,
                            "clean": _url(r["clean"]), "preview": _url(r["preview"])})
        except Exception as e:
            results.append({"sb_id": sid, "ok": False, "error": str(e)})
    return {"ok": all(r["ok"] for r in results), "results": results}


def generate_director_draft(payload):
    """旧版 LLM 生图草图（llm_image 模式，保留兼容）。"""
    pid, sb_id = payload.get("pid"), payload.get("sb_id")
    if not str(pid).isdigit() or not str(sb_id).isdigit():
        return {"ok": False, "error": "pid 或 sb_id 无效"}
    try:
        media = _build_media(int(pid))
        draft = media.generate_director_draft_image(int(sb_id), use_continuation=False)
        return {"ok": True, "draft_path": draft, "url": _url(draft)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def update_video_prompt(payload):
    pid, sb_id = payload.get("pid"), payload.get("sb_id")
    if not (str(pid).isdigit() and str(sb_id).isdigit()):
        return {"ok": False, "error": "pid / sb_id 无效"}
    if payload.get("prompt") is None:
        return {"ok": False, "error": "缺少 prompt"}
    path = ROOT / "projects" / str(pid) / "video_prompts.json"
    prompts = _read_json(path) or {}
    prompts[str(sb_id)] = payload["prompt"]
    _write_json(path, prompts)
    return {"ok": True}


def redo_storyboards(payload):
    """删除指定分镜的产物（按 scope），使对应阶段重跑时只重做这些分镜。"""
    pid, sb_ids = payload.get("pid"), payload.get("sb_ids") or []
    scope = payload.get("scope", "all")
    if not (str(pid).isdigit() and sb_ids):
        return {"ok": False, "error": "pid / sb_ids 无效"}
    if scope not in STAGE_OF_SCOPE:
        return {"ok": False, "error": "scope 需为 keyframe / video / all"}
    base = ROOT / "projects" / str(pid)
    ids = {str(i) for i in sb_ids}
    removed = []

    def rm(p):
        try:
            Path(p).unlink()
            removed.append(str(Path(p).relative_to(ROOT)))
        except OSError:
            pass

    # 1) 分镜关键帧 + 多机位候选 + 状态复位
    if scope in ("keyframe", "all"):
        sb_path = base / "storyboard" / "storyboard.json"
        sbs = _read_json(sb_path) or []
        for s in sbs:
            if str(s.get("id")) not in ids:
                continue
            img = s.get("image_path")
            if img:
                p = Path(str(img).replace("\\", "/"))
                if not p.is_absolute():
                    p = ROOT / p
                stem = p.stem
                if p.exists():
                    rm(p)
                for cam in p.parent.glob(f"{stem}_cam*"):  # 多机位候选一并删除
                    rm(cam)
            s["image_path"] = None
            s["state"] = "未生成"
        _write_json(sb_path, sbs)

    # 2) 视频 / 末帧 / 清单条目（/（全量重做时）视频提示词）
    if scope in ("video", "all"):
        manifest_path = base / "video_manifest.json"
        manifest = _read_json(manifest_path) or {}
        for i in list(ids):
            vid = manifest.pop(str(i), None)
            if vid:
                p = Path(str(vid).replace("\\", "/"))
                if not p.is_absolute():
                    p = ROOT / p
                stem = p.stem
                if p.exists():
                    rm(p)
                for d in ("normalized", "trimmed", "end_frames"):
                    for f in (base / d).glob(f"{stem}*"):
                        rm(f)
                for f in (base / "end_frames").glob(f"sb_{i}.*"):
                    rm(f)
        _write_json(manifest_path, manifest)
        if scope == "all":
            vp_path = base / "video_prompts.json"
            prompts = _read_json(vp_path) or {}
            for i in ids:
                prompts.pop(str(i), None)
            _write_json(vp_path, prompts)
    return {"ok": True, "removed": removed, "scope": scope,
            "suggest_stages": STAGE_OF_SCOPE[scope]}

def update_asset(payload):
    pid, asset_id = payload.get("pid"), payload.get("asset_id")
    if not (str(pid).isdigit() and str(asset_id).isdigit()):
        return {"ok": False, "error": "pid / asset_id 无效"}
    path = ROOT / "projects" / str(pid) / "assets" / "assets.json"
    assets = _read_json(path) or []
    hit = next((a for a in assets if str(a.get("id")) == str(asset_id)), None)
    if hit is None:
        return {"ok": False, "error": f"资产 {asset_id} 不存在"}
    changed = []
    for field in ("prompt", "describe", "name"):
        if payload.get(field) is not None:
            hit[field] = payload[field]
            changed.append(field)
    if not changed:
        return {"ok": False, "error": "没有要修改的字段（prompt / describe / name）"}
    _write_json(path, assets)
    return {"ok": True, "changed": changed}


def redo_asset(payload):
    """删除资产图与 Master Reference 单图，使阶段①重跑时只重做该资产。"""
    pid, asset_id = payload.get("pid"), payload.get("asset_id")
    if not (str(pid).isdigit() and str(asset_id).isdigit()):
        return {"ok": False, "error": "pid / asset_id 无效"}
    base = ROOT / "projects" / str(pid)
    path = base / "assets" / "assets.json"
    assets = _read_json(path) or []
    hit = next((a for a in assets if str(a.get("id")) == str(asset_id)), None)
    if hit is None:
        return {"ok": False, "error": f"资产 {asset_id} 不存在"}
    removed = []

    def rm(p):
        try:
            Path(p).unlink()
            removed.append(str(Path(p).relative_to(ROOT)))
        except OSError:
            pass

    for field in ("image_path", "master_image_path"):
        p = hit.get(field)
        if p:
            fp = Path(str(p).replace("\\", "/"))
            if not fp.is_absolute():
                fp = ROOT / fp
            if fp.exists():
                rm(fp)
            hit[field] = None
    _write_json(path, assets)
    return {"ok": True, "removed": removed, "suggest_stages": ["assets"]}


def _automation_status():
    """直读 ZCode 自动化库（只读），拿到真实触发时间/启用状态/下次执行。
    用户在 ZCode「自动化」页面修改后，看板无需任何操作即自动同步。"""
    cfg = _read_json(DASHBOARD_DIR / "schedule.json") or {}
    auto = cfg.get("automation") or {}
    db, aid = auto.get("db"), auto.get("id")
    out = {"found": False, "time": None, "cron": None, "enabled": None,
           "next_run": None, "last_run": None, "title": None}
    if not (db and aid):
        return out
    try:
        con = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute(
                "SELECT title, cron_expr, enabled, next_run_at, last_run_at "
                "FROM automations WHERE automation_id = ?", (aid,)).fetchone()
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return out
    if not row:
        return out
    title, cron, enabled, next_at, last_at = row
    out.update({"found": True, "title": title, "cron": cron, "enabled": bool(enabled)})
    if cron:
        p = str(cron).split()
        # 每天「分 时 * * *」形式 → HH:MM；其他复杂 cron 交由 next_run_at 展示
        if len(p) == 5 and p[2] == "*" and p[3] == "*" and p[4] == "*" \
                and p[0].isdigit() and p[1].isdigit():
            out["time"] = "%02d:%02d" % (int(p[1]), int(p[0]))
    if next_at:
        out["next_run"] = int(next_at / 1000)
    if last_at:
        out["last_run"] = int(last_at / 1000)
    return out


def _next_run(hhmm, enabled):
    """每天固定时刻的下一次触发时间戳；停用返回 None"""
    if not enabled:
        return None
    try:
        h, m = map(int, str(hhmm).split(":"))
    except ValueError:
        return None
    now = time.localtime()
    cand = time.mktime((now.tm_year, now.tm_mon, now.tm_mday, h, m, 0, 0, 0, -1))
    if cand <= time.time():
        cand += 86400
    return int(cand)


def schedule_info():
    """定时任务展示：触发时间/启用状态直读 ZCode 自动化库（自动化页面改完即同步），
    运行历史由 script_packs/ 的「日期_标题.json」与同名项目产出自动推导。"""
    auto = _automation_status()
    cfg = _read_json(DASHBOARD_DIR / "schedule.json") or {"tasks": []}
    tasks = []
    for t in cfg.get("tasks", []):
        t = dict(t)
        if auto["found"]:  # 自动化库为唯一事实来源
            if auto["time"]:
                t["time"] = auto["time"]
            t["enabled"] = auto["enabled"]
            t["next_run"] = auto["next_run"]
            t["last_run"] = auto["last_run"]
            t["cron"] = auto["cron"]
        else:  # 找不到自动化记录时退回本地配置推算
            t["next_run"] = _next_run(t.get("time", "09:00"), t.get("enabled", True))
        tasks.append(t)

    projects = []
    for pj in sorted((ROOT / "projects").glob("*/project/project.json")):
        conf = _read_json(pj) or {}
        base = pj.parent.parent
        sbs = _read_json(base / "storyboard" / "storyboard.json") or []
        vids = _read_json(base / "video_manifest.json") or {}
        final = next(base.glob("*_完整成片.mp4"), None)
        sub = next(base.glob("*_完整成片_字幕版.mp4"), None)
        projects.append({"pid": pj.parts[-3], "name": conf.get("name", ""),
                         "shots_done": len(vids), "shots_total": len(sbs),
                         "final": final.name if final else None,
                         "subtitle": sub.name if sub else None,
                         "mtime": _mtime(pj)})
    by_name = {p["name"]: p for p in projects}

    history = []
    packs_dir = ROOT / "script_packs"
    matched = set()
    if packs_dir.exists():
        for p in sorted(packs_dir.glob("*.json"), key=lambda x: x.name, reverse=True):
            m = re.match(r"(\d{4}-\d{2}-\d{2})[_-]?(.+)", p.name)
            if not m:
                continue
            date, title = m.group(1), re.sub(r"\.json$", "", m.group(2))
            info = _read_json(p) or {}
            proj = by_name.get(info.get("name", ""))
            if proj:
                matched.add(proj["pid"])
            history.append({"date": date, "title": title, "project": proj})
    # 未关联到剧本包的既有项目也列出（按修改时间倒序）
    for p in projects:
        if p["pid"] not in matched:
            history.append({"date": time.strftime("%Y-%m-%d", time.localtime(p["mtime"])),
                            "title": f"项目 #{p['pid']}", "project": p})
    history.sort(key=lambda h: h["date"], reverse=True)
    return {"tasks": tasks, "history": history, "running": run_status()["running"]}


# ---------------------------------------------------------------- 助手对话框（实时反馈）


def _chat_path(pid):
    """对话留档：项目内问题存项目目录，全局问题存 dashboard 目录"""
    if pid and str(pid).isdigit():
        return ROOT / "projects" / str(pid) / "feedback.json"
    return DASHBOARD_DIR / "feedback_global.json"


def chat_history(pid):
    return {"ok": True, "messages": _read_json(_chat_path(pid)) or []}


CHAT_SYSTEM = (
    "你是漫剧自动制作工坊 Drama Factory 的值班助手。用户会反馈制作过程中的问题，"
    "你根据系统提供的实时运行状态、阶段进度、分镜清单和日志尾部进行诊断回答。"
    "回答要求：直接了当、给出可执行的下一步建议；中文回复。\n"
    "如需执行操作，可在回复末尾单独一行输出 ACTION JSON（只会展示为按钮，由用户确认后执行）：\n"
    '重跑阶段: ACTION: {"type":"rerun_stage","stage":"assets|storyboard|prompts|video|render|subtitles"}\n'
    '重做分镜: ACTION: {"type":"redo_shots","sb_ids":[16],"scope":"keyframe|video|all"}\n'
    "无需要求时不要输出 ACTION。不要谎报日志里没有的事实。"
)


def chat_send(payload):
    pid = str(payload.get("pid") or "").strip()
    msg = (payload.get("message") or "").strip()
    if not msg:
        return {"ok": False, "error": "消息不能为空"}
    path = _chat_path(pid)
    hist = _read_json(path) or []
    hist.append({"t": int(time.time()), "role": "user", "text": msg})
    reply, action = "", None
    try:
        from drama_factory.agnes import AgnesClient
        from drama_factory.config import load_agnes_config

        ctx = {"run": {k: v for k, v in run_status().items() if k in ("running", "pid", "step", "returncode")}}
        if pid.isdigit():
            st = build_state(pid)
            ctx["project"] = {"id": st["id"], "name": st["config"].get("name", "")}
            ctx["stages"] = st["stages"]
            ctx["storyboards"] = [{"id": s["id"], "state": s["state"], "has_video": bool(s["video"]),
                                   "duration": s["duration"]} for s in st["storyboards"]]
            ctx["log_tail"] = latest_log(pid, tail=30)["lines"]
        messages = [{"role": "system", "content": CHAT_SYSTEM + "\n\n[实时状态]\n" + json.dumps(ctx, ensure_ascii=False)}]
        for m in hist[-12:]:
            messages.append({"role": "user" if m["role"] == "user" else "assistant",
                             "content": m["text"]})
        client = AgnesClient(load_agnes_config())
        res = client.chat(messages=messages, temperature=0.3, timeout=150,
                          retries=1, max_output_tokens=700)
        reply = (res.get("text") or "").strip() or "（助手无返回）"
        m_action = re.search(r"ACTION:\s*(\{.*\})", reply)
        if m_action:
            try:
                action = json.loads(m_action.group(1))
                reply = reply[:m_action.start()].strip()
            except ValueError:
                pass
    except Exception as e:
        reply = f"助手暂时不可用：{e}"
    hist.append({"t": int(time.time()), "role": "assistant", "text": reply, "action": action})
    _write_json(path, hist[-200:])
    return {"ok": True, "reply": reply, "action": action}


QC_LAYERS = [
    {"key": "prompt_qc", "name": "视频提示词机检", "scope": "逐镜",
     "desc": "段落结构、英文残留、说话人标注、台词防入画、路径泄漏；3 轮不过即拒绝落盘"},
    {"key": "keyframe_qc", "name": "关键帧单帧质检", "scope": "逐镜",
     "desc": "人物数量/多视图、贴图融合、乱码伪文字、动漫风格（真人实拍严重违规）；不合格强化修复"},
    {"key": "review", "name": "关键帧整体审查", "scope": "跨镜批量",
     "desc": "跨镜头对比画风一致性、构图融合、字幕水印；不合格注入审查意见重生成"},
    {"key": "style_guard", "name": "视频风格守卫", "scope": "逐镜",
     "desc": "视频生成后抽帧判定动漫/真人；跑偏删除重生成（每镜最多 2 轮）"},
    {"key": "consistency", "name": "跨镜一致性守卫", "scope": "环节级",
     "desc": "视频阶段跑完后全镜头抽帧横向对比：同角色跨镜服装/形象/画风一致性，不一致整轮重生成（≤2轮）"},
    {"key": "completeness", "name": "成片完整性拦截", "scope": "全片",
     "desc": "任一分镜缺视频即拒绝拼接成片，不产出残缺版本"},
    {"key": "audio_qc", "name": "对白语音 QC（whisper）", "scope": "逐镜",
     "desc": "转写与期望对白比对覆盖率、开头乱码音节；不合格重生成≤2轮后择优录取"},
]


def _qc_parse_logs(pid, shots):
    """从管线/音频QC日志解析逐镜校验事件（后写的日志覆盖先写的）。"""
    per = {sid: {"keyframe_qc": [], "review": [], "prompt_qc": [], "style_guard": [],
                 "consistency": [], "audio_qc": []}
           for sid in shots}
    pipe_logs = sorted(
        list(ROOT.glob(f"output_pipeline_p{pid}*.log")) + list((ROOT / "projects" / str(pid)).glob("*.log")),
        key=lambda c: c.stat().st_mtime)
    audio_logs = sorted(ROOT.glob(f"output_audio_qc_p{pid}*.log"), key=lambda c: c.stat().st_mtime)

    def put(sid, cat, text):
        if sid in per:
            per[sid][cat].append(text)

    cur = None
    for path in pipe_logs:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    m = re.match(r"\[pipeline\] 正在生成分镜 (\d+) 主机位关键帧", line)
                    if m:
                        cur = int(m.group(1))
                        continue
                    m = re.match(r"\[pipeline\] 分镜 (\d+) 关键帧画面检查未通过: (.+?)，执行第(\d+)轮强化修复", line)
                    if m:
                        put(int(m.group(1)), "keyframe_qc", f"质检未打回修复（第{m.group(3)}轮）:{m.group(2)[:60]}")
                        continue
                    m = re.match(r"\[pipeline\] 关键帧质检发现严重问题（SCORE=(\d+)）: (.+)", line)
                    if m and cur is not None:
                        put(cur, "keyframe_qc", f"严重问题(SCORE={m.group(1)}):{m.group(2)[:60]}")
                        continue
                    m = re.match(r"\[pipeline\] 关键帧质检发现非严重问题（SCORE=(\d+)）", line)
                    if m and cur is not None:
                        put(cur, "keyframe_qc", f"非严重(SCORE={m.group(1)})")
                        continue
                    m = re.match(r"\[pipeline\] 分镜 (\d+) 第\d+轮强化修复复检通过", line)
                    if m:
                        put(int(m.group(1)), "keyframe_qc", "修复后复检通过")
                        continue
                    m = re.match(r"\[pipeline\] 分镜 (\d+) 整体审查为非严重问题（SCORE=(\d+)）", line)
                    if m:
                        put(int(m.group(1)), "review", f"非严重(SCORE={m.group(2)})")
                        continue
                    m = re.match(r"\[pipeline\] 分镜 (\d+) 整体审查未通过", line)
                    if m:
                        put(int(m.group(1)), "review", "审查未打回重生成")
                        continue
                    m = re.match(r"\[pipeline\] 分镜 (\d+) 视频提示词已生成并校验落盘", line)
                    if m:
                        put(int(m.group(1)), "prompt_qc", "机检通过落盘")
                        continue
                    m = re.match(r"\[pipeline\] 分镜 (\d+) 提示词生成失败: (.+)", line)
                    if m:
                        put(int(m.group(1)), "prompt_qc", f"机检3轮不过:{m.group(2)[:60]}")
                        continue
                    m = re.match(r"\[pipeline\] 【拦截】分镜 (\d+) 视频风格跑偏（(.+?)）", line)
                    if m:
                        put(int(m.group(1)), "style_guard", f"拦截重生成:{m.group(2)[:50]}")
                        continue
                    m = re.match(r"\[pipeline\] 分镜 (\d+) 视频风格仍跑偏", line)
                    if m:
                        put(int(m.group(1)), "style_guard", "重试2次仍跑偏，保留并警告")
                        continue
                    m = re.search(r"【环节守卫】跨镜一致性检出不合格 \[([^\]]*)\]", line)
                    if m:
                        for sid in re.findall(r"\d+", m.group(1)):
                            put(int(sid), "consistency", "跨镜不一致，环节级重生成")
                        continue
        except OSError:
            continue
    for path in audio_logs:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    m = re.search(r"\[[^\]]+\] 分镜(\d+) 覆盖率=([\d.]+)", line)
                    if m:
                        ok = not line.upper().startswith("[FAIL")
                        put(int(m.group(1)), "audio_qc", f"{'合格' if ok else '不合格'}(覆盖率{m.group(2)})")
                        continue
                    m = re.search(r"【择优录取】分镜(\d+)", line)
                    if m:
                        put(int(m.group(1)), "audio_qc", "重生成达上限，择优录取")
                        continue
        except OSError:
            continue
    # 每镜每类只保留最后一条事件
    return {sid: {k: (v[-1] if v else "") for k, v in cats.items()} for sid, cats in per.items()}


def qc_overview(pid):
    base = ROOT / "projects" / str(pid)
    sbs = _read_json(base / "storyboard" / "storyboard.json") or []
    prompts = _read_json(base / "video_prompts.json") or {}
    manifest = _read_json(base / "video_manifest.json") or {}
    budget = _read_json(base / "qc_budget.json") or {}
    shots = [s["id"] for s in sbs]
    per = _qc_parse_logs(pid, shots)

    def layer_status(key):
        done = sum(1 for sid in shots if per[sid][key])
        return done, f"{done}/{len(shots)}"

    n_prompt_ok = sum(1 for sid in shots if str(sid) in prompts)
    n_video = sum(1 for sid in shots if manifest.get(str(sid)))
    final_ok = bool(list(base.glob("*_完整成片_字幕版.mp4")))
    audio_logs = list(ROOT.glob(f"output_audio_qc_p{pid}*.log"))
    audio_all_pass = any("全部合格" in c.read_text(encoding="utf-8", errors="replace")
                         for c in audio_logs) if audio_logs else False

    layers = []
    for L in QC_LAYERS:
        k = L["key"]
        if k == "prompt_qc":
            status = "done" if shots and n_prompt_ok >= len(shots) else ("warn" if n_prompt_ok else "pending")
            detail = f"{n_prompt_ok}/{len(shots)} 镜机检通过落盘"
        elif k == "keyframe_qc":
            n_kf = sum(1 for s in sbs if s.get("image_path"))
            fixed = sum(1 for sid in shots if "修复" in per[sid]["keyframe_qc"])
            status = "done" if shots and n_kf >= len(shots) else ("warn" if n_kf else "pending")
            detail = f"{n_kf}/{len(shots)} 镜有关键帧 · {fixed} 镜曾打回修复 · 重生成预算 {budget.get('regen_used', 0)}/{budget.get('limit', 5)}"
        elif k == "review":
            n_bad = sum(1 for sid in shots if "未打回" in per[sid]["review"] or "非严重" in per[sid]["review"])
            status = "done" if shots and n_kf >= len(shots) else ("warn" if n_bad else "pending")
            detail = "全部通过" if status == "done" and not n_bad else (f"{n_bad} 镜有审查记录" if n_bad else "未见异常记录")
        elif k == "style_guard":
            n_style = sum(1 for sid in shots if per[sid]["style_guard"])
            status = "warn" if n_style else ("done" if n_video else "pending")
            detail = f"{n_style} 镜曾触发拦截重生成" if n_style else ("已生成视频均通过风格抽检" if n_video else "尚无视频")
        elif k == "completeness":
            status = "done" if n_video >= len(shots) and shots else ("warn" if n_video else "pending")
            detail = f"当前 {n_video}/{len(shots)} 镜有视频，齐全才允许拼接"
        else:  # audio_qc
            if audio_all_pass:
                status, detail = "done", "全部镜头对白合格"
            elif audio_logs:
                status = "warn"
                n_bad = sum(1 for sid in shots if "不合格" in per[sid]["audio_qc"])
                detail = f"{n_bad} 镜有不合格记录（重生成/择优处理）"
            else:
                status, detail = "pending", "尚未执行（管线完成后单独运行 audio_qc_whisper.py）"
        layers.append({**L, "status": status, "detail": detail})

    shot_rows = [{"id": sid,
                  "keyframe_qc": per[sid]["keyframe_qc"] or ("有图" if sbs[i].get("image_path") else ""),
                  "review": per[sid]["review"],
                  "prompt_qc": per[sid]["prompt_qc"] or ("已落盘" if str(sid) in prompts else ""),
                  "style_guard": per[sid]["style_guard"],
                  "consistency": per[sid]["consistency"],
                  "audio_qc": per[sid]["audio_qc"]}
                 for i, sid in enumerate(shots)]
    return {"layers": layers, "shots": shot_rows}


def agent_outputs(pid):
    """Agent 中间产物：故事骨架 / 改编策略 / 剧本规划 / 结构化分镜表（按需拉取，避免轮询膨胀）"""
    base = ROOT / "projects" / str(pid)
    plan = _read_json(base / "plan" / "plan_data.json") or {}
    flow = _read_json(base / "flow" / "flow_text.json") or {}
    table_raw = flow.get("storyboardTable")
    try:
        table = json.loads(table_raw) if isinstance(table_raw, str) and table_raw.strip() else (table_raw or None)
    except ValueError:
        table = None
    return {"ok": True,
            "storySkeleton": plan.get("storySkeleton"),
            "adaptationStrategy": plan.get("adaptationStrategy"),
            "scriptPlan": flow.get("scriptPlan"),
            "storyboardTable": table,
            "storyboardTableRaw": table if table else (table_raw or None)}


# ---------------------------------------------------------------- HTTP


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # 静默访问日志，避免刷屏

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        """解析 POST JSON 体；非法报 ValueError（由 do_POST 统一转 400），非对象同样拒绝。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            obj = json.loads(self.rfile.read(max(0, length)) or b"{}")
        except ValueError as e:
            raise ValueError("请求体不是合法 JSON") from e
        if not isinstance(obj, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return obj

    def do_GET(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)
        if path == "/" or path == "/index.html":
            return self._serve_file(DASHBOARD_DIR / "index.html", "text/html; charset=utf-8")
        if path.startswith("/files/"):
            return self._serve_static(unquote(path[len("/files/"):]).split("?")[0])
        if path == "/api/projects":
            return self._send(200, discover_projects())
        if path == "/api/state":
            pid = (qs.get("pid") or [""])[0]
            if not pid.isdigit():
                return self._send(400, {"error": "pid 无效"})
            return self._send(200, build_state(pid))
        if path == "/api/log":
            pid = (qs.get("pid") or [""])[0]
            try:
                tail = int((qs.get("tail") or ["120"])[0])
                offset = int((qs.get("offset") or ["0"])[0])
            except ValueError:
                return self._send(400, {"error": "tail / offset 必须是整数"})
            return self._send(200, latest_log(pid, tail, offset))
        if path == "/api/run":
            return self._send(200, run_status())
        if path == "/api/options":
            return self._send(200, get_options())
        if path == "/api/topics":
            return self._send(200, get_topic_registry())
        if path == "/api/schedule":
            return self._send(200, schedule_info())
        if path == "/api/chat":
            pid = (qs.get("pid") or [""])[0]
            return self._send(200, chat_history(pid))
        if path == "/api/qc":
            pid = (qs.get("pid") or [""])[0]
            if not pid.isdigit():
                return self._send(400, {"error": "pid 无效"})
            return self._send(200, qc_overview(pid))
        if path == "/api/agent_outputs":
            pid = (qs.get("pid") or [""])[0]
            if not pid.isdigit():
                return self._send(400, {"error": "pid 无效"})
            return self._send(200, agent_outputs(pid))
        if path == "/api/director/layout":
            pid = (qs.get("pid") or [""])[0]
            sb_id = (qs.get("sb_id") or [""])[0]
            if not (pid.isdigit() and sb_id.isdigit()):
                return self._send(400, {"error": "pid / sb_id 无效"})
            return self._send(200, director_state(pid, int(sb_id)))
        if path == "/api/director/library":
            return self._send(200, director_library())
        if path == "/api/director/animatic":
            pid = (qs.get("pid") or [""])[0]
            sb_id = (qs.get("sb_id") or [""])[0]
            if not (pid.isdigit() and sb_id.isdigit()):
                return self._send(400, {"error": "pid / sb_id 无效"})
            force = (qs.get("force") or ["0"])[0] in ("1", "true")
            return self._send(200, director_animatic(int(pid), int(sb_id), force=force))
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self._body()
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        try:
            return self._route_post(path, body)
        except Exception as e:  # 单请求异常不炸线程，统一兜成 500 JSON
            return self._send(500, {"error": f"服务器内部错误: {type(e).__name__}: {e}"})

    def _route_post(self, path, body):
        if path == "/api/run":
            return self._send(200, start_run(body))
        if path == "/api/run/stop":
            with _run_lock:
                proc, steps, name = _run["proc"], _run["steps"], _run["pid"]
                steps.clear()  # 停止时丢弃后续步骤
            if proc and proc.poll() is None:
                proc.terminate()
                return self._send(200, {"ok": True, "stopped": name})
            return self._send(200, {"ok": False, "error": "当前没有运行中的任务"})
        if path == "/api/create":
            return self._send(200, create_project(body))
        if path == "/api/storyboard/update":
            return self._send(200, update_storyboard(body))
        if path == "/api/generate_director_draft":
            return self._send(200, generate_director_draft(body))
        if path == "/api/director/library":
            return self._send(200, director_library())
        if path == "/api/director/layout/save":
            return self._send(200, director_save_layout(body))
        if path == "/api/director/auto":
            return self._send(200, director_auto(body))
        if path == "/api/video_prompt/update":
            return self._send(200, update_video_prompt(body))
        if path == "/api/storyboard/redo":
            return self._send(200, redo_storyboards(body))
        if path == "/api/chat":
            return self._send(200, chat_send(body))
        if path == "/api/asset/update":
            return self._send(200, update_asset(body))
        if path == "/api/asset/redo":
            return self._send(200, redo_asset(body))
        return self._send(404, {"error": "not found"})

    def _serve_file(self, path, ctype, download_name=None):
        """支持 HTTP Range（视频播放/拖动进度必需）+ 大文件分块流式发送"""
        try:
            size = os.path.getsize(path)
        except OSError:
            return self._send(404, {"error": "not found"})
        range_header = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False
        if range_header:
            m = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
            if m and (m.group(1) or m.group(2)):
                if m.group(1):  # bytes=a-b / bytes=a-
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(int(m.group(2)), size - 1)
                else:            # bytes=-n（末尾 n 字节）
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                partial = True
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        # 静态资源 URL 带 ?v=mtime 版本号，内容变更即换 URL，可放心长缓存；
        # 前端每 2s 轮询重建 DOM，若无缓存头，图片下载会被反复中断永远完不成
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download_name:
            self.send_header("Content-Disposition", f'inline; filename="{download_name}"')
        self.end_headers()
        try:
            with open(path, "rb") as f:
                f.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # 浏览器拖动进度/切换页面时中断属正常

    def _serve_static(self, rel):
        target = (ROOT / rel).resolve()
        if not str(target).startswith(str(ROOT.resolve())):
            return self._send(403, {"error": "forbidden"})
        if not target.is_file():
            return self._send(404, {"error": "not found"})
        ext = target.suffix.lower()
        ctypes = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
                  ".webp": "image/webp", ".gif": "image/gif", ".mp4": "video/mp4",
                  ".json": "application/json; charset=utf-8", ".log": "text/plain; charset=utf-8"}
        self._serve_file(target, ctypes.get(ext, "application/octet-stream"))


def main():
    ap = argparse.ArgumentParser(description="Drama Factory 漫剧自动制作工厂")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[dashboard] Drama Factory: http://{args.host}:{args.port}/  (根目录 {ROOT})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
