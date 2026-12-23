"""按项目落盘的内容存储（全部项目数据，无数据库）。

存储边界约定（workspace.db 已废除）：
- 移入项目文件：项目配置（project）、小说章节（novel）、剧本（script）、
  资产及资产提示词（assets）、分镜面板（storyboard，含 video_desc 与图片提示词 prompt）、
  planData（storySkeleton/adaptationStrategy）、flowText（scriptPlan/storyboardTable）、
  视频任务记录（videos，含视频提示词）、Agent 对话记忆（memories）。

目录布局（根目录 = 项目工作区根目录）：
    projects/{pid}/
      project.json                 # {"id","name","type","intro","art_style","story_style",
                                   #   "video_ratio","image_model","video_model","video_mode"}
      novel/novel.json             # [{"chapter_index","chapter","chapter_data","event","event_state"}]
      script/scripts.json          # [{"id","name","content"}]
      assets/assets.json           # [{"id","assets_id","name","type","describe","prompt",
                                   #   "image_path","master_image_path","start_time"}]
      storyboard/storyboard.json   # [{"id","project_id","script_id","video_desc","prompt",
                                   #   "track","scene_id","duration","associate_assets_ids",
                                   #   "should_generate_image","image_path","state","reason",
                                   #   "action_group","end_frame_path","camera_angle","director_draft_path"}]
      plan/plan_data.json          # {"storySkeleton": "...", ...}
      flow/flow_text.json          # {"scriptPlan": "...", ...}
      video/videos.json            # [{"id","project_id","script_id","prompt","duration",
                                   #   "reference_paths","file_path","state","reason"}]
      memories/memories.json       # [{"id","isolation_key","type","role","name","content",
                                   #   "embedding","related_message_ids","summarized","create_time"}]

所有读写经由单一 RLock 串行化（视频阶段线程池会并发访问），JSON 落盘采用
临时文件 + 原子替换，避免并发写坏文件。
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

PROJECT_FILE = ("project", "project.json")
NOVEL_FILE = ("novel", "novel.json")
SCRIPTS_FILE = ("script", "scripts.json")
ASSETS_FILE = ("assets", "assets.json")
STORYBOARD_FILE = ("storyboard", "storyboard.json")
PLAN_FILE = ("plan", "plan_data.json")
FLOW_FILE = ("flow", "flow_text.json")
VIDEO_FILE = ("video", "videos.json")
MEMORIES_FILE = ("memories", "memories.json")


class ProjectFileStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    # ── 基础读写 ─────────────────────────────────────────
    def project_dir(self, project_id: int) -> Path:
        d = self.root / str(int(project_id))
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _path(self, project_id: int, spec: tuple[str, str]) -> Path:
        d = self.project_dir(project_id) / spec[0]
        d.mkdir(parents=True, exist_ok=True)
        return d / spec[1]

    @staticmethod
    def _read_json(path: Path, default):
        if not path.exists():
            return default() if callable(default) else default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return default() if callable(default) else default

    @staticmethod
    def _write_json(path: Path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)

    def all_project_ids(self) -> list[int]:
        ids = []
        if self.root.exists():
            for d in self.root.iterdir():
                if d.is_dir() and d.name.isdigit():
                    ids.append(int(d.name))
        return sorted(ids)

    # ── 剧本 ─────────────────────────────────────────────
    def scripts(self, project_id: int) -> list[dict]:
        with self._lock:
            return self._read_json(self._path(project_id, SCRIPTS_FILE), list)

    def save_scripts(self, project_id: int, scripts: list[dict]):
        with self._lock:
            self._write_json(self._path(project_id, SCRIPTS_FILE), scripts)

    # ── 资产 ─────────────────────────────────────────────
    def assets(self, project_id: int) -> list[dict]:
        with self._lock:
            return self._read_json(self._path(project_id, ASSETS_FILE), list)

    def save_assets(self, project_id: int, assets: list[dict]):
        with self._lock:
            self._write_json(self._path(project_id, ASSETS_FILE), assets)

    # ── 分镜面板 ─────────────────────────────────────────
    def storyboards(self, project_id: int) -> list[dict]:
        with self._lock:
            return self._read_json(self._path(project_id, STORYBOARD_FILE), list)

    def save_storyboards(self, project_id: int, sbs: list[dict]):
        with self._lock:
            self._write_json(self._path(project_id, STORYBOARD_FILE), sbs)

    # ── planData / flowText ──────────────────────────────
    def plan_values(self, project_id: int) -> dict:
        with self._lock:
            return self._read_json(self._path(project_id, PLAN_FILE), dict)

    def save_plan_values(self, project_id: int, values: dict):
        with self._lock:
            self._write_json(self._path(project_id, PLAN_FILE), values)

    def flow_texts(self, project_id: int) -> dict:
        with self._lock:
            return self._read_json(self._path(project_id, FLOW_FILE), dict)

    def save_flow_texts(self, project_id: int, values: dict):
        with self._lock:
            self._write_json(self._path(project_id, FLOW_FILE), values)

    # ── 视频任务记录 ─────────────────────────────────────
    def videos(self, project_id: int) -> list[dict]:
        with self._lock:
            return self._read_json(self._path(project_id, VIDEO_FILE), list)

    def save_videos(self, project_id: int, records: list[dict]):
        with self._lock:
            self._write_json(self._path(project_id, VIDEO_FILE), records)

    # ── 项目配置 ─────────────────────────────────────────
    def project(self, project_id: int):
        with self._lock:
            return self._read_json(self._path(project_id, PROJECT_FILE), dict)

    def save_project(self, project_id: int, data: dict):
        with self._lock:
            self._write_json(self._path(project_id, PROJECT_FILE), data)

    # ── 小说章节 ─────────────────────────────────────────
    def novel(self, project_id: int) -> list[dict]:
        with self._lock:
            return self._read_json(self._path(project_id, NOVEL_FILE), list)

    def save_novel(self, project_id: int, chapters: list[dict]):
        with self._lock:
            self._write_json(self._path(project_id, NOVEL_FILE), chapters)

    # ── Agent 对话记忆 ───────────────────────────────────
    def memories(self, project_id: int) -> list[dict]:
        with self._lock:
            return self._read_json(self._path(project_id, MEMORIES_FILE), list)

    def save_memories(self, project_id: int, rows: list[dict]):
        with self._lock:
            self._write_json(self._path(project_id, MEMORIES_FILE), rows)
