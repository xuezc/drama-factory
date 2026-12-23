"""通用 Agent 运行器：等价于 drama_factory 中 ai-sdk 的 streamText + tools 循环。

Tool 定义（dict）：
    {"name": str, "description": str, "parameters": json-schema dict, "execute": callable(kwargs)->str}

run_agent() 以多步循环驱动模型：模型返回 tool_calls 则逐个执行并把结果作为 role=tool 消息回填，
直到模型输出纯文本或达到最大步数。返回 (final_text, full_text_with_steps)。
"""
from __future__ import annotations

import json
import time
import traceback
from typing import Any, Callable, Optional

from .agnes import AgnesClient


class Tool:
    def __init__(self, name: str, description: str, parameters: dict, execute: Callable[..., Any]):
        self.name = name
        self.description = description
        self.parameters = parameters
        self.execute = execute

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "parameters": self.parameters}


DEFAULT_PRINTER = Callable[..., None]


def _default_print(kind: str, text: str) -> None:
    """kind: reasoning | content | tool_call | tool_result | info"""
    import sys

    if kind == "reasoning":
        sys.stdout.write(f"\033[2m{text}\033[0m")
        sys.stdout.flush()
    elif kind == "content":
        sys.stdout.write(text)
        sys.stdout.flush()
    elif kind == "tool_call":
        args = text if len(text) <= 200 else text[:200] + "…"
        sys.stdout.write(f"\n\033[36m→ 调用工具 {args}\033[0m\n")
    elif kind == "tool_result":
        result = text if len(text) <= 300 else text[:300] + f"…（共{len(text)}字）"
        sys.stdout.write(f"\033[36m← {result}\033[0m\n")
    elif kind == "info":
        sys.stdout.write(f"\n\033[33m[{text}]\033[0m\n")
    if kind in ("tool_result", "info"):
        sys.stdout.flush()


def run_agent(
    client: AgnesClient,
    system: str,
    messages: list[dict],
    tools: Optional[dict[str, Tool]] = None,
    max_steps: int = 80,
    model: Optional[str] = None,
    temperature: Optional[float] = None,
    on_event: Optional[Callable[[str, str], None]] = None,
) -> str:
    """运行一个带工具的 agent 会话，返回最终文本回复。messages 会被就地追加。"""
    printer = on_event or _default_print
    tool_list = [t.spec() for t in (tools or {}).values()]
    final_text = ""

    for step in range(max_steps):
        result = client.chat(
            messages=messages,
            tools=tool_list or None,
            model=model,
            temperature=temperature,
            stream_callback=lambda kind, delta: printer(kind, delta),
        )
        printer("info", f"（第{step + 1}步结束）\n")

        assistant_msg: dict[str, Any] = {"role": "assistant", "content": result["text"] or None}
        if result["tool_calls"]:
            assistant_msg["tool_calls"] = [
                {
                    "id": tc["id"] or f"call_{step}_{i}",
                    "type": "function",
                    "function": {"name": tc["name"], "arguments": tc["arguments"] or "{}"},
                }
                for i, tc in enumerate(result["tool_calls"])
            ]
        messages.append(assistant_msg)

        if not result["tool_calls"]:
            final_text = result["text"]
            break

        for tc in result["tool_calls"]:
            name = tc["name"]
            try:
                args = json.loads(tc["arguments"] or "{}")
            except json.JSONDecodeError:
                args = {}
            printer("tool_call", f"{name}({json.dumps(args, ensure_ascii=False)})")
            tool = (tools or {}).get(name)
            if tool is None:
                output = json.dumps({"error": f"未找到工具 {name}"}, ensure_ascii=False)
            else:
                try:
                    output = tool.execute(**args)
                    if output is None:
                        output = "操作成功"
                    if not isinstance(output, str):
                        output = json.dumps(output, ensure_ascii=False)
                except Exception as e:  # 工具错误回传给模型，由其决策下一步
                    output = json.dumps({"error": f"{e}"}, ensure_ascii=False)
                    printer("info", f"工具 {name} 执行出错: {e}")
                    traceback.print_exc()
            printer("tool_result", str(output))
            messages.append(
                {"role": "tool", "tool_call_id": tc["id"] or f"call_{step}", "content": output}
            )
    else:
        printer("info", "达到最大步数，强制结束")

    return final_text


def simple_invoke(
    client: AgnesClient,
    system: str,
    user: str,
    assistant_preamble: str = "",
    model: Optional[str] = None,
    temperature: Optional[float] = None,
) -> str:
    """一次性文本调用（对应 drama_factory 的 u.Ai.Text(...).invoke）。"""
    messages: list[dict] = []
    if system:
        messages.append({"role": "system", "content": system})
    if assistant_preamble:
        messages.append({"role": "assistant", "content": assistant_preamble})
    messages.append({"role": "user", "content": user})
    result = client.chat(messages=messages, model=model, temperature=temperature)
    return result["text"]
