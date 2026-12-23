"""drama-factory：漫剧生成 Agent 框架的 Python 实现（Agnes 生图/生视频）。

提示词全部保留于 prompts/ 目录（原样复制自 drama_factory data/skills 与 data/modelPrompt）。
"""
from .agnes import AgnesClient
from .config import Settings, load_agnes_config
from .llm import Tool, run_agent, simple_invoke
from .media import MediaPipeline, get_art_prompt
from .memory import Memory
from .production_agent import ProductionAgent
from .script_agent import ScriptAgent
from .workspace import Workspace

__all__ = [
    "AgnesClient",
    "Settings",
    "Workspace",
    "Memory",
    "MediaPipeline",
    "ScriptAgent",
    "ProductionAgent",
    "Tool",
    "run_agent",
    "simple_invoke",
    "get_art_prompt",
    "load_agnes_config",
]
