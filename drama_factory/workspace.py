"""工作区（无数据库：全部项目数据按项目落盘到文件）。

存储边界（workspace.db 已废除）：
- 项目文件（projects/{pid}/）：项目配置 project.json、小说章节 novel/novel.json、
  剧本 script/scripts.json、资产及提示词 assets/assets.json、分镜面板
  storyboard/storyboard.json（video_desc/图片提示词）、plan/plan_data.json、
  flow/flow_text.json、视频记录 video/videos.json（含视频提示词）、
  Agent 对话记忆 memories/memories.json —— 布局见 drama_factory/project_files.py 模块说明。
- SQLite 与 workspace.db 不再使用。
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Optional

from .config import Settings
from .llm import Tool
from .project_files import ProjectFileStore


class Workspace:
    def __init__(self, settings: Settings, client=None, project_id: Optional[int] = None):
        self.settings = settings
        self.client = client
        self.project_id = project_id
        # 全部项目数据按项目落盘（项目配置/小说/剧本/资产/分镜/提示词/视频记录/记忆）
        self.projects_root = Path(settings.workspace_db).parent / "projects"
        self.files = ProjectFileStore(self.projects_root)

    # ── 项目文件存储（唯一数据来源）──────────────────────
    def _resolve_pid(self, project_id: Optional[int] = None) -> int:
        pid = project_id or self.project_id
        if pid:
            return int(pid)
        return self.ensure_project()["id"]

    @staticmethod
    def _norm_asset_record(r: dict, project_id: int) -> dict:
        return {
            "id": r["id"], "project_id": project_id,
            "assets_id": r.get("assets_id"),
            "name": r.get("name") or "", "type": r.get("type") or "tool",
            "describe": r.get("describe") or "", "prompt": r.get("prompt") or "",
            "image_path": r.get("image_path"),
            "master_image_path": r.get("master_image_path"),
            "start_time": r.get("start_time"),
        }

    @staticmethod
    def _norm_storyboard_record(r: dict, project_id: int) -> dict:
        return {
            "id": r["id"], "project_id": project_id,
            "script_id": r.get("script_id", 0),
            "video_desc": r.get("video_desc") or "", "prompt": r.get("prompt") or "",
            "track": r.get("track") or "", "scene_id": r.get("scene_id"),
            "duration": r.get("duration", 5.0),
            "associate_assets_ids": r.get("associate_assets_ids") or "[]",
            "should_generate_image": 1 if r.get("should_generate_image", 1) else 0,
            "image_path": r.get("image_path"),
            "state": r.get("state") or "未生成",
            "reason": r.get("reason"),
            "action_group": r.get("action_group"),
            "end_frame_path": r.get("end_frame_path"),
            "camera_angle": r.get("camera_angle"),
            "director_draft_path": r.get("director_draft_path"),
        }

    # ── 项目 ─────────────────────────────────────────────
    def ensure_project(self, project_id: Optional[int] = None) -> dict:
        pid = project_id or self.project_id
        if pid:
            row = self.files.project(int(pid))
            if row:
                return row
        if pid:
            # 显式指定 pid 且尚不存在：按默认设置在该 pid 下创建。
            # 注意 files.project() 读取时会顺手 mkdir 空目录，此时 all_project_ids()
            # 已包含 pid，不能再取 all_project_ids()[-1]+1，否则会漂移成 pid+1 的幽灵项目
            new_pid = int(pid)
        else:
            # 未指定项目时返回第一个已有项目；一个项目都没有时按默认设置创建
            for pid_existing in self.files.all_project_ids():
                row = self.files.project(pid_existing)
                if row:
                    return row
            ids = self.files.all_project_ids()
            new_pid = ids[-1] + 1 if ids else 1
        s = self.settings
        row = {
            "id": new_pid,
            "name": s.project_name, "type": s.project_type, "intro": s.project_intro,
            "art_style": s.art_style, "story_style": s.story_style,
            "video_ratio": s.video_ratio,
            "image_model": s.image_model, "video_model": s.video_model,
            "video_mode": s.video_mode,
        }
        self.files.save_project(new_pid, row)
        return row

    def list_projects(self) -> list[dict]:
        rows = []
        for pid in self.files.all_project_ids():
            p = self.files.project(pid)
            if p:
                rows.append(p)
        return rows

    def update_project(self, project_id: Optional[int] = None, **fields):
        pid = self._resolve_pid(project_id)
        p = self.files.project(pid) or self.ensure_project(pid)
        p.update(fields)
        self.files.save_project(pid, p)
        return p

    def project_info_prompt(self) -> str:
        """对应 scriptAgent 中的 projectInfo 注入。"""
        p = self.ensure_project()
        chapters = len(self.files.novel(p["id"]))
        return "\n".join(
            [
                "## 项目信息",
                f"小说名称：{p['name'] or '未知'}",
                f"小说类型：{p['type'] or '未知'}",
                f"小说简介：{p['intro'] or '无'}",
                f"目标改编影视视觉手册|画风：{p['art_style'] or '无'}",
                f"目标改编视频画幅：{p['video_ratio'] or '16:9'}",
                f"章节数量：{chapters}章",
            ]
        )

    def model_info_prompt(self) -> str:
        """对应 productionAgent 中的 modelInfo（图像/视频模型 + 多参标记）。"""
        p = self.ensure_project()
        try:
            mode = json.loads(p["video_mode"] or "")
        except (json.JSONDecodeError, TypeError):
            mode = p["video_mode"] or ""
        is_ref = isinstance(mode, list)
        return (
            "项目使用的模型如下：\n"
            f"图像模型：{p['image_model']}\n"
            f"视频模型：{p['video_model']}\n"
            f"多参：{'是' if is_ref else '否'}"
        )

    # ── 小说 / 剧本 ──────────────────────────────────────
    def import_novel(self, text: str, project_id: Optional[int] = None):
        """把整本小说按 '第N章' 粗略切章导入。"""
        pid = self._resolve_pid(project_id) if (project_id or self.project_id) else self.ensure_project()["id"]
        parts = re.split(r"(第[0-9零一二三四五六七八九十百千]+章[^\n]*)", text)
        chapters = []
        if parts[0].strip():
            chapters.append(("第0章 序", parts[0]))
        for i in range(1, len(parts) - 1, 2):
            chapters.append((parts[i].strip(), parts[i + 1]))
        rows = self.files.novel(pid)
        start_idx = max((r.get("chapter_index") or 0) for r in rows) + 1 if rows else 1
        for offset, (title, body) in enumerate(chapters):
            rows.append({
                "chapter_index": start_idx + offset, "chapter": title,
                "chapter_data": body.strip(), "event": None, "event_state": None,
            })
        self.files.save_novel(pid, rows)
        return len(chapters)

    def list_novel(self, project_id: Optional[int] = None) -> list[dict]:
        return sorted(self.files.novel(self._resolve_pid(project_id)), key=lambda r: r.get("chapter_index") or 0)

    def count_chapters(self, project_id: Optional[int] = None) -> int:
        return len(self.files.novel(self._resolve_pid(project_id)))

    def set_chapter_events(self, events: dict[int, str]):
        """events: {chapter_index: 事件描述}"""
        pid = self._resolve_pid()
        rows = self.files.novel(pid)
        for r in rows:
            idx = r.get("chapter_index")
            if idx in events:
                r["event"] = events[idx]
                r["event_state"] = "已完成"
        self.files.save_novel(pid, rows)

    def get_chapter_events(self, chapter_indexs: list[int], project_id: Optional[int] = None) -> list[dict]:
        """按章节号取章节标题与事件（scriptAgent get_novel_events 工具）。"""
        want = {int(i) for i in chapter_indexs}
        rows = [r for r in self.list_novel(project_id) if r.get("chapter_index") in want]
        return [{"chapter_index": r["chapter_index"], "chapter": r.get("chapter") or "", "event": r.get("event") or ""} for r in rows]

    def get_chapter_text(self, chapter_index: int, project_id: Optional[int] = None) -> str:
        """按章节号取章节原文（scriptAgent get_novel_text 工具）。"""
        for r in self.list_novel(project_id):
            if r.get("chapter_index") == int(chapter_index):
                return r.get("chapter_data") or ""
        return ""

    # ── planData（scriptAgent 工作区，按项目落盘）─────────
    def get_plan_value(self, key: str, project_id: Optional[int] = None) -> str:
        return self.files.plan_values(self._resolve_pid(project_id)).get(key, "")

    def set_plan_value(self, key: str, value: str, project_id: Optional[int] = None):
        pid = self._resolve_pid(project_id)
        values = self.files.plan_values(pid)
        values[key] = value
        self.files.save_plan_values(pid, values)

    def insert_scripts(self, items: list[dict]):
        pid = self._resolve_pid()
        scripts = self.files.scripts(pid)
        next_id = self._next_id("script", scripts)
        for it in items:
            scripts.append({"id": next_id, "name": it["name"], "content": it["content"]})
            next_id += 1
        self.files.save_scripts(pid, scripts)

    def list_scripts(self, project_id: Optional[int] = None) -> list[dict]:
        return self.files.scripts(self._resolve_pid(project_id))

    def get_scripts_by_ids(self, ids: list[int], project_id: Optional[int] = None) -> list[dict]:
        want = {int(i) for i in ids}
        return [s for s in self.list_scripts(project_id) if s["id"] in want]

    # ── flowData（productionAgent 工作区，按项目落盘）─────
    def get_flow_text(self, key: str, project_id: Optional[int] = None) -> str:
        return self.files.flow_texts(self._resolve_pid(project_id)).get(key, "")

    def set_flow_text(self, key: str, value: str, project_id: Optional[int] = None):
        pid = self._resolve_pid(project_id)
        values = self.files.flow_texts(pid)
        values[key] = value
        self.files.save_flow_texts(pid, values)

    def get_script_text(self, project_id: Optional[int] = None) -> str:
        """已写剧本（o_script）的拼接。"""
        rows = self.list_scripts(project_id)
        return "\n\n".join(f"{r['name']}\n\n{r['content']}" for r in rows)

    # ── 资产（项目文件存储）──────────────────────────────
    def _next_id(self, kind: str, records: list[dict]) -> int:
        """同 kind 的 ID 全局唯一：取所有项目文件中的最大 ID + 1。"""
        max_id = 0
        for pid in self.files.all_project_ids() or [self._resolve_pid()]:
            items = self.files.assets(pid) if kind == "assets" else (
                self.files.storyboards(pid) if kind == "storyboard" else (
                    self.files.videos(pid) if kind == "video" else self.files.scripts(pid)
                )
            )
            for it in items:
                max_id = max(max_id, int(it["id"]))
        return max_id + 1

    def list_assets(self, project_id: Optional[int] = None) -> list[dict]:
        return self.files.assets(self._resolve_pid(project_id))

    def get_asset(self, asset_id: int, project_id: Optional[int] = None) -> Optional[dict]:
        aid = int(asset_id)
        for a in self.list_assets(project_id):
            if a["id"] == aid:
                return a
        if project_id is None:
            # 未指定项目时全项目兜底查找（历史 ID 全局唯一）
            for pid in self.files.all_project_ids():
                for a in self.files.assets(pid):
                    if a["id"] == aid:
                        return a
        return None

    def insert_asset(self, record: dict, project_id: Optional[int] = None) -> int:
        pid = self._resolve_pid(project_id)
        assets = self.files.assets(pid)
        record = dict(record)
        record.setdefault("id", self._next_id("assets", assets))
        record["project_id"] = pid
        record = self._norm_asset_record({**{
            "assets_id": None, "describe": "", "prompt": "",
            "image_path": None, "master_image_path": None, "start_time": None,
        }, **record}, pid)
        assets.append(record)
        self.files.save_assets(pid, assets)
        return record["id"]

    def update_asset(self, asset_id: int, **fields):
        aid = int(asset_id)
        pid = self._resolve_pid()
        assets = self.files.assets(pid)
        for a in assets:
            if a["id"] == aid:
                a.update(fields)
                self.files.save_assets(pid, assets)
                return
        # 未指定项目时兜底全项目查找
        if self.project_id is None and fields:
            for scan_pid in self.files.all_project_ids():
                scan = self.files.assets(scan_pid)
                for a in scan:
                    if a["id"] == aid:
                        a.update(fields)
                        self.files.save_assets(scan_pid, scan)
                        return
        raise RuntimeError(f"资产不存在 ID={asset_id}")

    def delete_asset(self, asset_id: int, project_id: Optional[int] = None) -> bool:
        aid = int(asset_id)
        pid = self._resolve_pid(project_id)
        assets = self.files.assets(pid)
        remaining = [a for a in assets if a["id"] != aid]
        if len(remaining) == len(assets):
            return False
        self.files.save_assets(pid, remaining)
        return True

    def assets_tree(self, project_id: Optional[int] = None) -> list[dict]:
        """返回资产列表，每个资产带 derive 数组（对应 flowDataSchema.assets）。"""
        rows = self.list_assets(project_id)
        base: list[dict] = []
        by_id: dict[int, dict] = {}
        for r in rows:
            item = {
                "id": r["id"], "name": r["name"], "type": r["type"],
                "prompt": r.get("prompt") or "", "desc": r.get("describe") or "",
                "image_path": r.get("image_path"), "derive": [],
            }
            by_id[r["id"]] = item
            base.append(item)
        for r in rows:
            if r.get("assets_id"):
                parent = by_id.get(r["assets_id"])
                if parent and by_id[r["id"]] in base:
                    base.remove(by_id[r["id"]])
                    parent["derive"].append(by_id[r["id"]])
        return base

    # ── 分镜面板（项目文件存储）──────────────────────────
    def list_storyboards(self, project_id: Optional[int] = None, order_by: str = "id") -> list[dict]:
        pid = self._resolve_pid(project_id)
        rows = self.files.storyboards(pid)
        if order_by == "scene_id":
            for r in rows:
                if not r.get("scene_id"):
                    r["scene_id"] = r.get("track") or f"scene_{r['id']}"
            self.files.save_storyboards(pid, rows)
            return sorted(rows, key=lambda r: (r.get("scene_id") or "", r["id"]))
        return sorted(rows, key=lambda r: r["id"])

    def get_storyboard(self, sb_id: int, project_id: Optional[int] = None) -> Optional[dict]:
        sid = int(sb_id)
        for s in self.list_storyboards(project_id):
            if s["id"] == sid:
                return s
        if project_id is None:
            for pid in self.files.all_project_ids():
                for s in self.files.storyboards(pid):
                    if s["id"] == sid:
                        return s
        return None

    def insert_storyboard(self, project_id: int, fields: dict) -> int:
        pid = int(project_id)
        sbs = self.files.storyboards(pid)
        record = self._norm_storyboard_record({**{
            "script_id": 0, "video_desc": "", "prompt": "", "track": "",
            "duration": 5.0, "associate_assets_ids": "[]", "should_generate_image": 1,
        }, **fields, "id": self._next_id("storyboard", sbs)}, pid)
        sbs.append(record)
        self.files.save_storyboards(pid, sbs)
        return record["id"]

    def update_storyboard_field(self, sb_id: int, field: str, value):
        """安全更新分镜单字段（含内容字段：video_desc/prompt/duration 等）。"""
        allowed = {
            "scene_id", "action_group", "end_frame_path", "camera_angle",
            "image_path", "state", "reason", "video_desc", "prompt",
            "duration", "associate_assets_ids", "should_generate_image", "track",
            "director_draft_path",
        }
        if field not in allowed:
            raise ValueError(f"不允许更新的字段: {field}")
        sid = int(sb_id)
        pid = self._resolve_pid()
        sbs = self.files.storyboards(pid)
        for s in sbs:
            if s["id"] == sid:
                s[field] = value
                self.files.save_storyboards(pid, sbs)
                return
        if self.project_id is None:
            for scan_pid in self.files.all_project_ids():
                scan = self.files.storyboards(scan_pid)
                for s in scan:
                    if s["id"] == sid:
                        s[field] = value
                        self.files.save_storyboards(scan_pid, scan)
                        return
        raise RuntimeError(f"分镜不存在 ID={sb_id}")

    def storyboard_assets_map(self, storyboard_ids: list[int]) -> dict[int, list[int]]:
        """分镜ID -> 有序关联资产ID列表（含生成了主图或三视图的）。"""
        result: dict[int, list[int]] = {}
        for sid in storyboard_ids:
            sb = self.get_storyboard(sid)
            if not sb:
                continue
            try:
                ids = json.loads(sb.get("associate_assets_ids") or "[]")
            except (json.JSONDecodeError, TypeError):
                ids = []
            valid_ids = []
            for i in ids:
                asset = self.get_asset(int(i))
                if not asset:
                    continue
                has_img = bool(asset.get("image_path") or asset.get("master_image_path"))
                if has_img:
                    valid_ids.append(int(i))
            result[sid] = valid_ids
        return result

    def get_scene_storyboards(self, project_id: int) -> list[dict]:
        """按 (scene_id, id) 顺序返回项目全部分镜（scene_id 为空时回退 track 再回退 id 排序）。"""
        return self.list_storyboards(project_id, order_by="scene_id")

    def prev_storyboard_in_group(self, sb_id: int) -> Optional[dict]:
        """同一动作组（action_group 非空）中序号紧邻在前的前置分镜；无组或为组首则 None。"""
        row = self.get_storyboard(sb_id)
        if not row or not row.get("action_group"):
            return None
        prev = None
        for s in self.list_storyboards(row["project_id"]):
            if s.get("action_group") == row["action_group"] and s["id"] < row["id"] and (prev is None or s["id"] > prev["id"]):
                prev = s
        return prev

    def next_storyboard_in_group(self, sb_id: int) -> Optional[dict]:
        """同一动作组中序号紧邻在后的后继分镜。"""
        row = self.get_storyboard(sb_id)
        if not row or not row.get("action_group"):
            return None
        nxt = None
        for s in self.list_storyboards(row["project_id"]):
            if s.get("action_group") == row["action_group"] and s["id"] > row["id"] and (nxt is None or s["id"] < nxt["id"]):
                nxt = s
        return nxt

    def set_storyboard_field(self, sb_id: int, field: str, value):
        """兼容别名：更新分镜单字段。"""
        self.update_storyboard_field(sb_id, field, value)

    # ── 视频任务记录（含视频提示词，按项目落盘）──────────
    def list_videos(self, project_id: Optional[int] = None) -> list[dict]:
        return sorted(self.files.videos(self._resolve_pid(project_id)), key=lambda v: v["id"])

    def save_video_record(self, project_id: int, prompt: str, duration: float,
                          reference_paths: list, file_path: str,
                          state: str = "生成成功", reason=None, script_id: int = 0) -> int:
        pid = int(project_id)
        records = self.files.videos(pid)
        record = {
            "id": self._next_id("video", records),
            "project_id": pid, "script_id": script_id,
            "prompt": prompt, "duration": duration,
            "reference_paths": json.dumps(reference_paths, ensure_ascii=False),
            "file_path": file_path, "state": state, "reason": reason,
        }
        records.append(record)
        self.files.save_videos(pid, records)
        return record["id"]

    # ── Agent 对话记忆（按项目落盘）──────────────────────
    def list_memories(self, project_id: Optional[int] = None) -> list[dict]:
        return self.files.memories(self._resolve_pid(project_id))

    def save_memories(self, rows: list[dict], project_id: Optional[int] = None):
        self.files.save_memories(self._resolve_pid(project_id), rows)

    # ── XML 工作区标签解析（前端 setPlanData 的服务端等价物）──
    def apply_script_agent_xml(self, text: str) -> dict:
        """解析编剧子Agent输出中的 <storySkeleton>/<adaptationStrategy>/<scriptItem> 并写入工作区。"""
        import re

        applied: dict[str, int] = {}
        for tag in ("storySkeleton", "adaptationStrategy"):
            m = re.search(rf"<{tag}>([\s\S]*?)</{tag}>", text)
            if m:
                self.set_plan_value(tag, m.group(1).strip())
                applied[tag] = 1
        script_items = re.findall(
            r"<scriptItem\s+name=['\"]([^'\"]*)['\"]\s*>([\s\S]*?)</scriptItem>", text
        )
        if script_items:
            self.insert_scripts([{"name": n.strip(), "content": c.strip()} for n, c in script_items])
        applied["scriptItem"] = len(script_items)
        return applied

    def apply_production_agent_xml(self, text: str) -> dict:
        """解析执行导演输出中的 <scriptPlan>/<storyboardTable> 并写入工作区。"""
        import re

        applied: dict[str, int] = {}
        for tag in ("scriptPlan", "storyboardTable"):
            m = re.search(rf"<{tag}>([\s\S]*?)</{tag}>", text)
            if m:
                self.set_flow_text(tag, m.group(1).strip())
                applied[tag] = 1
        return applied


def remove_all_xml_tags(text: str) -> str:
    """对应 drama_factory 的 removeAllXmlTags。"""
    text = re.sub(r"<([a-zA-Z][\w-]*)(\s+[^>]*)?>([\s\S]*?)</\1>", "", text)
    text = re.sub(r"<([a-zA-Z][\w-]*)(\s+[^>]*)?/>", "", text)
    text = re.sub(r"</?[a-zA-Z][\w-]*(\s+[^>]*)?>", "", text)
    return text.strip()


def make_script_agent_tools(ws: Workspace, log) -> dict[str, Tool]:
    """scriptAgent 执行层工具：get_novel_events / get_planData / get_novel_text / get_script_content。"""
    project_id = ws.ensure_project()["id"]

    def get_novel_events(chapterIndexs: list[int]):
        rows = ws.get_chapter_events([int(i) for i in chapterIndexs])
        return "\n".join(f"第{r['chapter_index']}章，标题:{r['chapter']}，事件:{r['event']}" for r in rows) or "无数据"

    def get_planData(key: str):
        return ws.get_plan_value(key) or "无数据"

    def get_novel_text(chapterIndex: str):
        text = ws.get_chapter_text(int(chapterIndex))
        return text or "无数据"

    def get_script_content(ids: list[str]):
        rows = ws.get_scripts_by_ids([int(i) for i in ids])
        return "\n".join(f'<scriptItem name="{r["name"]}">{r["content"]}</scriptItem>' for r in rows) or "无数据"

    return {
        "get_novel_events": Tool(
            name="get_novel_events",
            description="获取章节事件",
            parameters={
                "type": "object",
                "properties": {
                    "chapterIndexs": {"type": "array", "items": {"type": "number"}, "description": "章节的编号"}
                },
                "required": ["chapterIndexs"],
            },
            execute=get_novel_events,
        ),
        "get_planData": Tool(
            name="get_planData",
            description="获取工作区数据",
            parameters={
                "type": "object",
                "properties": {
                    "key": {"type": "string", "enum": ["storySkeleton", "adaptationStrategy", "script"], "description": "数据key"}
                },
                "required": ["key"],
            },
            execute=get_planData,
        ),
        "get_novel_text": Tool(
            name="get_novel_text",
            description="获取小说章节原始文本内容",
            parameters={
                "type": "object",
                "properties": {"chapterIndex": {"type": "string", "description": "章节编号"}},
                "required": ["chapterIndex"],
            },
            execute=get_novel_text,
        ),
        "get_script_content": Tool(
            name="get_script_content",
            description="获取剧本本内容",
            parameters={
                "type": "object",
                "properties": {
                    "ids": {"type": "array", "items": {"type": "string"}, "description": "脚本id"}
                },
                "required": ["ids"],
            },
            execute=get_script_content,
        ),
    }


def make_production_agent_tools(ws: Workspace, media, log) -> dict[str, Tool]:
    """productionAgent 执行层工具（对应 productionAgent/tools.ts）。"""
    project_id = ws.ensure_project()["id"]

    flow_labels = {
        "script": "剧本",
        "scriptPlan": "拍摄计划",
        "assets": "衍生资产",
        "storyboardTable": "分镜表",
        "storyboard": "分镜面板",
    }

    def get_flowData(key: str):
        if key == "script":
            return ws.get_script_text() or "无数据"
        if key == "scriptPlan":
            return ws.get_flow_text("scriptPlan") or "无数据"
        if key == "storyboardTable":
            return ws.get_flow_text("storyboardTable") or "无数据"
        if key == "assets":
            return json.dumps(ws.assets_tree(), ensure_ascii=False, indent=1)
        if key == "storyboard":
            rows = ws.list_storyboards()
            items = [
                {
                    "id": r["id"], "videoDesc": r.get("video_desc"), "prompt": r.get("prompt"),
                    "track": r.get("track"), "duration": r.get("duration"),
                    "associateAssetsIds": json.loads(r.get("associate_assets_ids") or "[]"),
                    "shouldGenerateImage": str(r.get("should_generate_image")),
                    "state": r.get("state"),
                }
                for r in rows
            ]
            return json.dumps(items, ensure_ascii=False, indent=1)
        return "无数据"

    def add_deriveAsset(assetsId: int, name: str, desc: str, id: Optional[int] = None):
        parent = ws.get_asset(int(assetsId))
        if not parent:
            return "关联的资产不存在"
        if id:
            ws.update_asset(int(id), name=name, describe=desc)
            new_id = int(id)
            log(f"已更新衍生资产，ID: {new_id}")
        else:
            new_id = ws.insert_asset(
                {"assets_id": int(assetsId), "name": name, "type": parent["type"],
                 "describe": desc, "start_time": int(time.time() * 1000)},
                project_id=project_id,
            )
            log(f"已新增衍生资产，ID: {new_id}")
        return f"操作成功，衍生资产ID: {new_id}"

    def del_deriveAsset(assetsId: int, id: int):
        ws.delete_asset(int(id))
        log(f"已删除衍生资产，ID: {id}")
        return "删除成功"

    def generate_deriveAsset(ids: list[int]):
        # 同步执行，直接返回结果（原版为异步发起）
        media.generate_asset_images([int(i) for i in ids])
        return f"已生成衍生资产，ID: {ids}"

    def generate_storyboard(ids: list[int]):
        media.generate_storyboard_images([int(i) for i in ids])
        return f"已生成分镜，ID: {ids}"

    def add_flowData_storyboard(
        videoDesc: str,
        track: str,
        duration: float,
        shouldGenerateImage: str,
        prompt: Optional[str] = None,
        associateAssetsIds: Optional[list[int]] = None,
        actionGroup: Optional[str] = None,
        sceneId: Optional[str] = None,
    ):
        new_sb_id = ws.insert_storyboard(
            project_id,
            {
                "video_desc": videoDesc, "prompt": prompt, "track": str(track),
                "duration": float(duration),
                "associate_assets_ids": json.dumps(associateAssetsIds or []),
                "should_generate_image": 1 if shouldGenerateImage == "true" else 0,
                "state": "未生成",
                "action_group": actionGroup, "scene_id": sceneId,
            },
        )
        return f"新增分镜成功，ID: {new_sb_id}"

    return {
        "get_flowData": Tool(
            name="get_flowData",
            description="获取工作区数据",
            parameters={
                "type": "object",
                "properties": {
                    "key": {
                        "type": "string",
                        "enum": list(flow_labels),
                        "description": "数据key",
                    }
                },
                "required": ["key"],
            },
            execute=get_flowData,
        ),
        "add_deriveAsset": Tool(
            name="add_deriveAsset",
            description="新增或更新衍生资产",
            parameters={
                "type": "object",
                "properties": {
                    "assetsId": {"type": "number", "description": "关联的资产ID"},
                    "id": {"type": ["number", "null"], "description": "衍生资产ID,如果新增则为空"},
                    "name": {"type": "string", "description": "衍生资产名称"},
                    "desc": {"type": "string", "description": "衍生资产描述"},
                },
                "required": ["assetsId", "name", "desc"],
            },
            execute=add_deriveAsset,
        ),
        "del_deriveAsset": Tool(
            name="del_deriveAsset",
            description="删除衍生资产",
            parameters={
                "type": "object",
                "properties": {
                    "assetsId": {"type": "number", "description": "关联的资产ID"},
                    "id": {"type": "number", "description": "衍生资产ID"},
                },
                "required": ["assetsId", "id"],
            },
            execute=del_deriveAsset,
        ),
        "generate_deriveAsset": Tool(
            name="generate_deriveAsset",
            description="生成衍生资产图片",
            parameters={
                "type": "object",
                "properties": {
                    "ids": {"type": "array", "items": {"type": "number"}, "description": "需要生成的 衍生资产ID"}
                },
                "required": ["ids"],
            },
            execute=generate_deriveAsset,
        ),
        "generate_storyboard": Tool(
            name="generate_storyboard",
            description="生成分镜图片",
            parameters={
                "type": "object",
                "properties": {
                    "ids": {"type": "array", "items": {"type": "number"}, "description": "必须获取真实的分镜ID，支持批量生成"}
                },
                "required": ["ids"],
            },
            execute=generate_storyboard,
        ),
        "add_flowData_storyboard": Tool(
            name="add_flowData_storyboard",
            description="新增分镜面板到工作区",
            parameters={
                "type": "object",
                "properties": {
                    "videoDesc": {"type": "string", "description": "画面描述、场景、关联资产名称、时长、景别、运镜、角色动作、情绪、光影氛围、台词、音效、关联资产ID"},
                    "prompt": {"type": ["string", "null"], "description": "分镜图片提示词"},
                    "track": {"type": "string", "description": "分组"},
                    "duration": {"type": "number", "description": "视频推荐时间"},
                    "associateAssetsIds": {
                        "type": ["array", "null"],
                        "items": {"type": "number"},
                        "description": "该分镜所需的资产ID列表",
                    },
                    "shouldGenerateImage": {"type": "string", "enum": ["true", "false"], "description": "是否需要生成分镜图片"},
                    "actionGroup": {
                        "type": ["string", "null"],
                        "description": "动作组标识（多机位链式衔接用）：同一连续动作跨分镜的链条名称，如「喝水动作」。同组相邻分镜在视频阶段以上一分镜末帧作首帧无缝续接；独立镜头传 null",
                    },
                    "sceneId": {
                        "type": ["string", "null"],
                        "description": "场标识（如「场3」或场名）：同一场的连续分镜互为衔接候选，用于场景一致性；未提供时由 track 自动回填",
                    },
                },
                "required": ["videoDesc", "track", "duration", "shouldGenerateImage"],
            },
            execute=add_flowData_storyboard,
        ),
    }
