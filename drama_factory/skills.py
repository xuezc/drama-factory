"""技能系统（对应 drama_factory src/utils/agent/skillsTools.ts）。

- parse_frontmatter / scan_skills / build_skill_prompt：与原实现一致。
- create_skill_tools：activate_skill + read_skill_file 两个工具，带去激活与路径越界防护。
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from .config import SKILLS_DIR
from .llm import Tool

_FRONTMATTER_RE = re.compile(r"^\uFEFF?---[ \t]*\r?\n([\s\S]*?)\r?\n---[ \t]*(?:\r?\n|$)")


def _ensure_non_empty_body(body: str, fallback: str) -> str:
    trimmed = body.strip()
    return trimmed if trimmed else fallback


def parse_frontmatter(content: str) -> dict:
    """解析 SKILL.md frontmatter，返回 {name, description}。支持块标量 | 和 >。"""
    match = _FRONTMATTER_RE.match(content)
    if not match or not match.group(1):
        raise ValueError(f"技能文件缺少有效的 frontmatter，确保以 --- 包裹并包含 name 和 description 字段。{content[:120]}")

    result: dict[str, str] = {}
    lines = re.split(r"\r?\n", match.group(1))

    i = 0
    while i < len(lines):
        line = lines[i]
        trimmed = line.strip()
        if not trimmed or trimmed.startswith("#"):
            i += 1
            continue
        key_match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not key_match:
            i += 1
            continue
        key = key_match.group(1).strip()
        raw_value = (key_match.group(2) or "").strip()
        i += 1
        if not key:
            continue
        # 块标量
        if re.match(r"^[>|][+-]?[0-9]*$", raw_value):
            is_folded = raw_value.startswith(">")
            block_lines: list[str] = []
            block_indent: Optional[int] = None
            while i < len(lines):
                current = lines[i]
                current_trimmed = current.strip()
                if current_trimmed == "":
                    if block_indent is not None:
                        block_lines.append("")
                    i += 1
                    continue
                current_indent = len(re.match(r"^\s*", current).group(0))
                if block_indent is None:
                    block_indent = current_indent
                if current_indent < block_indent:
                    break
                block_lines.append(current[block_indent:])
                i += 1
            if is_folded:
                folded = "\n".join(block_lines)
                folded = re.sub(r"\n{2,}", "\n\n", folded)
                folded = re.sub(r"([^\n])\n([^\n])", r"\1 \2", folded)
                result[key] = folded.strip()
            else:
                result[key] = "\n".join(block_lines).strip()
            continue
        result[key] = re.sub(r"^(['\"])([\s\S]*)\1$", r"\2", raw_value)

    if not result.get("name") or not result.get("description"):
        raise ValueError(f"技能文件缺少必要字段: name 或 description，确保 frontmatter 包含这两个字段。{content[:120]}")
    return {"name": result["name"], "description": result["description"]}


def scan_skills(folder_glob: str) -> list[str]:
    """支持 glob 模式（如 dir/*.md），返回绝对路径列表。"""
    import glob as _glob

    pattern = str(folder_glob).replace("\\", "/")
    return sorted(p for p in _glob.glob(pattern) if Path(p).is_file())


def build_skill_prompt(skills: list[dict]) -> str:
    entries = "\n".join(
        f"  <skill>\n    <name>{s['name']}</name>\n    <description>{s['description']}</description>\n  </skill>"
        for s in skills
    )
    return f"""## Skills
以下技能提供了专业任务的专用指令。
当任务与某个技能的描述匹配时，调用 activate_skill 工具并传入技能名称来加载完整指令。
加载后遵循技能指令执行任务，需要时调用 read_skill_file 读取资源文件内容。

<available_skills>
{entries}
</available_skills>"""


def create_skill_tools(skills: list[dict], secondary_files: Optional[list[str]] = None):
    """返回 ({name: Tool}, prompt)。skills 为 [{path, name, description}]。"""
    secondary_files = secondary_files or []
    activated: set[str] = set()
    skill_map = {s["name"]: s for s in skills}
    skill_names = [s["name"] for s in skills]
    skills_root = str(SKILLS_DIR.resolve())

    def activate_skill(name: str):
        if name in activated:
            return {"alreadyActive": True, "message": f'技能 "{name}" 已激活，无需重复加载'}
        matched = skill_map.get(name)
        if not matched:
            return {"error": f'未找到技能 "{name}"'}
        try:
            raw = Path(matched["path"]).read_text(encoding="utf-8")
        except OSError:
            return {"error": f'读取技能文件失败: {matched["path"]}'}
        activated.add(name)
        body = _ensure_non_empty_body(
            re.sub(r"^---\r?\n[\s\S]*?\r?\n---\r?\n?", "", raw, count=1), "该技能文件无正文内容。"
        )
        content = f'<skill_content name="{name}">\n'
        content += body + "\n\n"
        content += "使用 read_skill_file 工具读取资源文件。\n"
        if secondary_files:
            content += "\n<skill_resources>\n"
            for p in secondary_files:
                content += f"  <file>{p}</file>\n"
            content += "</skill_resources>\n"
        content += "</skill_content>"
        return {"content": content}

    def read_skill_file(file_path: str):
        normalized = file_path.strip()
        if not normalized:
            return {"error": "filePath 不能为空"}
        full = Path(skills_root, normalized).resolve()
        if skills_root not in str(full) and not str(full).startswith(skills_root):
            return {"error": "Access denied: path is outside skill directory"}
        try:
            body = full.read_text(encoding="utf-8")
        except OSError:
            return {"error": f"File not found: {file_path}"}
        safe_body = _ensure_non_empty_body(body, "该资源文件为空。")
        content = "<skill_content>\n"
        content += safe_body + "\n\n"
        content += "可以使用 read_skill_file 工具读取资源文件。\n"
        content += "</skill_content>"
        return {"content": content}

    tools = {
        "activate_skill": Tool(
            name="activate_skill",
            description=f"激活一个技能，加载其完整指令和捆绑资源列表到上下文。可用技能：{', '.join(skill_names)}",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "enum": skill_names, "description": "要激活的技能名称"}
                },
                "required": ["name"],
            },
            execute=activate_skill,
        ),
        "read_skill_file": Tool(
            name="read_skill_file",
            description="读取已激活技能目录下的资源文件。传入 activate_skill 返回的 skill_resources 中的文件路径。",
            parameters={
                "type": "object",
                "properties": {
                    "filePath": {"type": "string", "description": "资源文件的相对路径，来自 activate_skill 返回的 skill_resources"}
                },
                "required": ["filePath"],
            },
            execute=read_skill_file,
        ),
    }
    prompt = build_skill_prompt(skills)
    return tools, prompt


def load_skill_files(paths: list[str]) -> list[dict]:
    """读取一批技能 md 文件并解析 frontmatter，返回 [{path, name, description}]。"""
    out = []
    for p in paths:
        content = Path(p).read_text(encoding="utf-8")
        parsed = parse_frontmatter(content)
        out.append({"path": p, **parsed})
    return out
