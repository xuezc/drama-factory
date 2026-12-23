"""全局配置与路径。

约定：
- 提示词全部保留在 prompts/ 目录下（skills/ 与 modelPrompt/ 原样复制自 drama_factory）。
- 项目数据全部以 JSON 文件落盘在 projects/{pid}/ 下（无数据库，见 drama_factory/project_files.py）。
- Agnes API 配置读取 agnes.config.json（见 agnes.config.example.json），
  环境变量 AGNES_API_KEY / AGNES_BASE_URL 优先。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

# 项目根目录（drama-factory/）
ROOT = Path(__file__).resolve().parent.parent
PROMPTS_DIR = ROOT / "prompts"
SKILLS_DIR = PROMPTS_DIR / "skills"
MODEL_PROMPT_DIR = PROMPTS_DIR / "modelPrompt"

DEFAULT_WORKSPACE_DB = ROOT / "workspace.db"


@dataclass
class Settings:
    """可由 agnes.config.json 中 "drama_factory" 字段覆盖的运行参数。"""

    # 文本 / 图像 / 视频模型（Agnes 默认模型）
    text_model: str = "agnes-2.5-flash"
    image_model: str = "agnes-image-2.5-flash"
    video_model: str = "agnes-video-2.5-flash"

    # 生成参数
    image_size: str = "1K"            # 1K / 2K / 4K
    aspect_ratio: str = "16:9"        # 16:9 / 9:16
    video_resolution: str = "720P"
    image_concurrency: int = 3

    # 项目默认信息（决策层项目信息注入）
    project_name: str = "未命名项目"
    project_type: str = "未知"
    project_intro: str = "无"
    art_style: str = "2D_chinese_guofeng"       # art_skills 目录名
    story_style: str = "Comedy_humor"           # story_skills 目录名
    video_ratio: str = "16:9"
    # 视频模型模式：'singleImage'/'startEndRequired'/... 或 JSON 数组字符串（多参）
    video_mode: str = '["imageReference:3"]'

    # 生图渠道：agnes（默认）/ gptimg（haovio gpt-image-2）/ aixoras（异步任务接口）
    # key 单独存放在项目根目录 image_providers.json
    image_provider: str = "agnes"

    # 记忆系统
    messages_per_summary: int = 3
    summary_max_length: int = 500
    short_term_limit: int = 5
    summary_limit: int = 10
    rag_limit: int = 3

    workspace_db: str = str(DEFAULT_WORKSPACE_DB)


def load_agnes_config() -> dict:
    """读取 agnes.config.json（或环境变量），返回 {api_key, base_url, settings, api_keys}。

    api_keys（可选）：多 key 轮转池，视频阶段 429/queue-full 时自动换 key（冷却 120s）。
    """
    cfg_path = os.environ.get("AGNES_CONFIG", str(ROOT / "agnes.config.json"))
    cfg: dict = {}
    if os.path.exists(cfg_path):
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)

    api_key = os.environ.get("AGNES_API_KEY") or cfg.get("api_key") or ""
    base_url = os.environ.get("AGNES_BASE_URL") or cfg.get("base_url") or "https://apihub.agnes-ai.com/v1"
    settings = Settings()
    # 兼容旧版配置键 "toonflow"，新配置统一使用 "drama_factory"
    tf = cfg.get("drama_factory") or cfg.get("toonflow") or {}
    for k, v in tf.items():
        if hasattr(settings, k):
            setattr(settings, k, v)
    if not api_key:
        raise RuntimeError(
            "未找到 Agnes API Key。请在项目根目录下创建 agnes.config.json"
            '（参考 agnes.config.example.json），或设置环境变量 AGNES_API_KEY。'
        )
    return {"api_key": api_key, "base_url": base_url, "settings": settings,
            "api_keys": cfg.get("api_keys") or []}
