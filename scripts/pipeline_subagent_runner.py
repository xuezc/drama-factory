"""Drama Factory 子智能体流水线命令行执行入口 (pipeline_subagent_runner.py)。

用法示例：
  # 全流程由子智能体分阶段执行：
  python scripts/pipeline_subagent_runner.py --project_id 11

  # 指定执行特定阶段（例如：仅执行视频生成、渲染拼接与字幕）：
  python scripts/pipeline_subagent_runner.py --project_id 11 --stages video render subtitles

  # 执行语音 QC：
  python scripts/pipeline_subagent_runner.py --project_id 11 --stages audio_qc
"""

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from drama_factory.stage_subagents import PipelineOrchestrator


def main():
    parser = argparse.ArgumentParser(description="Drama Factory 子智能体流水线调度入口")
    parser.add_argument("--project_id", type=int, default=None, help="项目 ID")
    parser.add_argument(
        "--stages",
        nargs="+",
        default=None,
        choices=["assets", "storyboard", "prompts", "video", "render", "subtitles", "audio_qc"],
        help="指定执行的子智能体流程列表（默认执行全流程）",
    )
    parser.add_argument("--concurrency", type=int, default=3, help="视频生成阶段并发数")
    args = parser.parse_args()
    if not args.project_id:
        raise SystemExit("请用 --project_id 指定项目（先由 scripts/daily_new_project.py 初始化）")

    orchestrator = PipelineOrchestrator(
        project_id=args.project_id,
        stages=args.stages,
        concurrency=args.concurrency,
        root_dir=ROOT,
    )
    res = orchestrator.run()
    if not res.get("success"):
        sys.exit(1)


if __name__ == "__main__":
    main()
