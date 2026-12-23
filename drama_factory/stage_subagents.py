"""Drama Factory 六阶段子智能体执行框架 (Stage Subagents Architecture)。

通过将漫剧流水线的每个流程独立封装为专属子智能体（Subagent），
实现各阶段上下文隔离、执行监控、状态自治与最小化 Token 损耗：
1. AssetSubagent: 资产子智能体（三视图定角色、场景/道具生成、多视图一致性核对）
2. StoryboardSubagent: 分镜子智能体（关键帧生成、人物数量硬约束、构图质检闭环）
3. PromptSubagent: 提示词子智能体（视频提示词生成、防末帧漂移锚定注入、台词格式校验）
4. VideoSubagent: 视频子智能体（Agnes 多 Key 轮转并发调度、120s 冷却隔离、风格漂移闭环重试）
5. RenderSubagent: 渲染组装子智能体（FFmpeg 1080x1920 9:16 无损标准化、立体声音频对齐与无缝拼接）
6. SubtitleSubagent: 字幕子智能体（Whisper 语音切片提取、智能换行、字体样式与双语/中文字幕硬烧录）
7. AudioQCSubagent: 语音质检子智能体（基于 Whisper 的音画一致性检查、单镜头自动补录重试）
"""

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent


@dataclass
class StageResult:
    stage_name: str
    success: bool
    summary: str
    details: Dict[str, Any] = field(default_factory=dict)
    elapsed_seconds: float = 0.0


class BaseSubagent:
    """流水线子智能体基类"""

    def __init__(self, project_id: int, root_dir: Optional[Path] = None, logger: Optional[Callable[[str], None]] = None):
        self.project_id = project_id
        self.root_dir = root_dir or ROOT
        self.project_dir = self.root_dir / "projects" / str(project_id)
        self.logger = logger or (lambda msg: print(f"[{self.__class__.__name__}] {msg}", flush=True))

    def log(self, message: str):
        self.logger(message)

    def execute(self) -> StageResult:
        raise NotImplementedError


class AssetSubagent(BaseSubagent):
    """阶段 1：角色与场景资产子智能体"""

    def execute(self) -> StageResult:
        t0 = time.time()
        self.log(f"启动资产子智能体，执行项目 {self.project_id} 角色与场景资产构建…")
        cmd = [
            sys.executable,
            str(self.root_dir / "scripts" / "pipeline_master_run.py"),
            "--project_id", str(self.project_id),
            "--stage", "assets",
        ]
        ret = subprocess.run(cmd, cwd=str(self.root_dir), capture_output=True, text=True, encoding="utf-8", errors="replace")
        elapsed = time.time() - t0
        success = ret.returncode == 0
        summary = f"资产阶段{'完成' if success else '失败'}，耗时 {elapsed:.1f}s"
        return StageResult(stage_name="assets", success=success, summary=summary, details={"stdout_tail": ret.stdout[-500:], "stderr_tail": ret.stderr[-500:]}, elapsed_seconds=elapsed)


class StoryboardSubagent(BaseSubagent):
    """阶段 2：分镜关键帧与视觉质检子智能体"""

    def execute(self) -> StageResult:
        t0 = time.time()
        self.log(f"启动分镜子智能体，执行项目 {self.project_id} 分镜关键帧生成与人数/构图视觉审查…")
        cmd = [
            sys.executable,
            str(self.root_dir / "scripts" / "pipeline_master_run.py"),
            "--project_id", str(self.project_id),
            "--stage", "storyboard",
        ]
        ret = subprocess.run(cmd, cwd=str(self.root_dir), capture_output=True, text=True, encoding="utf-8", errors="replace")
        elapsed = time.time() - t0
        success = ret.returncode == 0
        summary = f"分镜关键帧阶段{'完成' if success else '失败'}，耗时 {elapsed:.1f}s"
        return StageResult(stage_name="storyboard", success=success, summary=summary, details={"stdout_tail": ret.stdout[-500:], "stderr_tail": ret.stderr[-500:]}, elapsed_seconds=elapsed)


class PromptSubagent(BaseSubagent):
    """阶段 3：视频提示词生成与校验子智能体"""

    def execute(self) -> StageResult:
        t0 = time.time()
        self.log(f"启动提示词子智能体，执行项目 {self.project_id} 视频提示词编排与防漂移锚定注入…")
        cmd = [
            sys.executable,
            str(self.root_dir / "scripts" / "pipeline_master_run.py"),
            "--project_id", str(self.project_id),
            "--stage", "prompts",
        ]
        ret = subprocess.run(cmd, cwd=str(self.root_dir), capture_output=True, text=True, encoding="utf-8", errors="replace")
        elapsed = time.time() - t0
        success = ret.returncode == 0
        summary = f"提示词阶段{'完成' if success else '失败'}，耗时 {elapsed:.1f}s"
        return StageResult(stage_name="prompts", success=success, summary=summary, details={"stdout_tail": ret.stdout[-500:], "stderr_tail": ret.stderr[-500:]}, elapsed_seconds=elapsed)


class VideoSubagent(BaseSubagent):
    """阶段 4：视频生成与 Key 轮转调度子智能体"""

    def __init__(self, project_id: int, concurrency: int = 3, **kwargs):
        super().__init__(project_id, **kwargs)
        self.concurrency = concurrency

    def execute(self) -> StageResult:
        t0 = time.time()
        self.log(f"启动视频子智能体，执行项目 {self.project_id} 分镜生视频（并发={self.concurrency}，多Key轮转 120s 冷却，风格漂移闭环）…")
        cmd = [
            sys.executable, "-u",
            str(self.root_dir / "scripts" / "pipeline_master_run.py"),
            "--project_id", str(self.project_id),
            "--stage", "video",
            "--concurrency", str(self.concurrency),
        ]
        ret = subprocess.run(cmd, cwd=str(self.root_dir), capture_output=True, text=True, encoding="utf-8", errors="replace")
        elapsed = time.time() - t0
        success = ret.returncode == 0
        video_dir = self.project_dir / "video"
        clips = list(video_dir.glob("sb_*_*.mp4")) if video_dir.exists() else []
        summary = f"视频生成阶段{'完成' if success else '中断'}，当前落盘分镜视频 {len(clips)} 个，耗时 {elapsed:.1f}s"
        return StageResult(stage_name="video", success=success, summary=summary, details={"clip_count": len(clips), "stdout_tail": ret.stdout[-500:], "stderr_tail": ret.stderr[-500:]}, elapsed_seconds=elapsed)


class RenderSubagent(BaseSubagent):
    """阶段 5：标准化转码与总片组装子智能体"""

    def execute(self) -> StageResult:
        t0 = time.time()
        self.log(f"启动渲染组装子智能体，执行项目 {self.project_id} 1080x1920 9:16 FFmpeg 无损串联合成…")
        cmd = [
            sys.executable,
            str(self.root_dir / "scripts" / "pipeline_master_run.py"),
            "--project_id", str(self.project_id),
            "--stage", "render",
        ]
        ret = subprocess.run(cmd, cwd=str(self.root_dir), capture_output=True, text=True, encoding="utf-8", errors="replace")
        elapsed = time.time() - t0
        success = ret.returncode == 0
        output_files = list(self.project_dir.glob("*_成片.mp4")) + list(self.project_dir.glob("*_完整成片.mp4"))
        summary = f"渲染组装阶段{'完成' if success else '失败'}，产出成片: {[f.name for f in output_files]}，耗时 {elapsed:.1f}s"
        return StageResult(stage_name="render", success=success, summary=summary, details={"output_files": [str(f) for f in output_files], "stdout_tail": ret.stdout[-500:]}, elapsed_seconds=elapsed)


class SubtitleSubagent(BaseSubagent):
    """阶段 6：字幕对齐与硬烧录子智能体"""

    def execute(self) -> StageResult:
        t0 = time.time()
        self.log(f"启动字幕子智能体，执行项目 {self.project_id} 台词字幕渲染与烧录…")
        cmd = [
            sys.executable,
            str(self.root_dir / "scripts" / "pipeline_master_run.py"),
            "--project_id", str(self.project_id),
            "--stage", "subtitles",
        ]
        ret = subprocess.run(cmd, cwd=str(self.root_dir), capture_output=True, text=True, encoding="utf-8", errors="replace")
        elapsed = time.time() - t0
        success = ret.returncode == 0
        sub_files = list(self.project_dir.glob("*完整成片*.mp4"))
        summary = f"字幕阶段{'完成' if success else '失败'}，带字幕成片: {[f.name for f in sub_files]}，耗时 {elapsed:.1f}s"
        return StageResult(stage_name="subtitles", success=success, summary=summary, details={"sub_files": [str(f) for f in sub_files], "stdout_tail": ret.stdout[-500:]}, elapsed_seconds=elapsed)


class AudioQCSubagent(BaseSubagent):
    """阶段 7：Whisper 语音质检与闭环修复子智能体"""

    def __init__(self, project_id: int, max_rounds: int = 2, regen: bool = True, **kwargs):
        super().__init__(project_id, **kwargs)
        self.max_rounds = max_rounds
        self.regen = regen

    def execute(self) -> StageResult:
        t0 = time.time()
        self.log(f"启动语音质检子智能体，执行项目 {self.project_id} Whisper 识别、台词对齐质检与自动重修…")
        cmd = [
            sys.executable,
            str(self.root_dir / "scripts" / "audio_qc_whisper.py"),
            "--project_id", str(self.project_id),
            "--max-rounds", str(self.max_rounds),
        ]
        if self.regen:
            cmd.append("--regen")

        ret = subprocess.run(cmd, cwd=str(self.root_dir), capture_output=True, text=True, encoding="utf-8", errors="replace")
        elapsed = time.time() - t0
        success = ret.returncode == 0
        summary = f"语音质检阶段{'通过' if success else '告警'}，耗时 {elapsed:.1f}s"
        return StageResult(stage_name="audio_qc", success=success, summary=summary, details={"stdout_tail": ret.stdout[-500:], "stderr_tail": ret.stderr[-500:]}, elapsed_seconds=elapsed)


class PipelineOrchestrator:
    """多阶段子智能体调度器 (Pipeline Orchestrator)"""

    STAGE_MAP = {
        "assets": AssetSubagent,
        "storyboard": StoryboardSubagent,
        "prompts": PromptSubagent,
        "video": VideoSubagent,
        "render": RenderSubagent,
        "subtitles": SubtitleSubagent,
        "audio_qc": AudioQCSubagent,
    }

    def __init__(self, project_id: int, stages: Optional[List[str]] = None, concurrency: int = 3, root_dir: Optional[Path] = None):
        self.project_id = project_id
        self.stages = stages or ["assets", "storyboard", "prompts", "video", "render", "subtitles", "audio_qc"]
        self.concurrency = concurrency
        self.root_dir = root_dir or ROOT
        self.history: List[StageResult] = []

    def run(self) -> Dict[str, Any]:
        print(f"============================================================")
        print(f"[Orchestrator] 启动项目 {self.project_id} 全流程子智能体调度管线")
        print(f"[Orchestrator] 编排流程: {' -> '.join(self.stages)}")
        print(f"============================================================", flush=True)

        for stage_name in self.stages:
            cls = self.STAGE_MAP.get(stage_name)
            if not cls:
                print(f"[Orchestrator] 未知流程阶段: {stage_name}，跳过", flush=True)
                continue

            kwargs = {}
            if stage_name == "video":
                kwargs["concurrency"] = self.concurrency

            agent = cls(self.project_id, root_dir=self.root_dir, **kwargs)
            res = agent.execute()
            self.history.append(res)
            print(f"[Orchestrator] 【{stage_name}】{res.summary}", flush=True)

            if not res.success:
                print(f"[Orchestrator] 流程 {stage_name} 失败，中断后续流水线", flush=True)
                return {"success": False, "failed_stage": stage_name, "history": [r.__dict__ for r in self.history]}

        print(f"============================================================")
        print(f"[Orchestrator] 项目 {self.project_id} 所有子智能体流程全部顺利交付 ✅")
        print(f"============================================================", flush=True)
        return {"success": True, "history": [r.__dict__ for r in self.history]}
