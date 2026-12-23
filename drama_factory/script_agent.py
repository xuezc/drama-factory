"""剧本 Agent（对应 drama_factory src/agents/scriptAgent/）。

- 决策层（统筹）：读 script_agent_decision.md，负责理解意图、拆解、派发。
- 执行子Agent（编剧）：故事骨架 / 改编策略 / 剧本编写，读对应技能提示词，
  以约定 XML 格式写入工作区（<storySkeleton> / <adaptationStrategy> / <scriptItem>）。
- 监督层（编辑）：script_agent_supervision.md。
- 决策层派发指令正文 ≤100 字；骨架/策略通过审核后才能进入下一阶段（由用户确认）。

所有提示词原样保留在 prompts/skills/ 下。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Optional

from .agnes import AgnesClient
from .config import SKILLS_DIR, Settings
from .llm import Tool, run_agent
from .memory import Memory
from .workspace import Workspace, make_script_agent_tools, remove_all_xml_tags

SKILL_FILES = {
    "decision": "script_agent_decision.md",
    "skeleton": "script_execution_skeleton.md",
    "adaptation": "script_execution_adaptation.md",
    "script": "script_execution_script.md",
    "supervision": "script_agent_supervision.md",
}


class ScriptAgent:
    def __init__(
        self,
        client: AgnesClient,
        settings: Optional[Settings] = None,
        ws: Optional[Workspace] = None,
        on_event: Optional[Callable[[str, str], None]] = None,
    ):
        self.client = client
        self.settings = settings or client.settings
        self.ws = ws or Workspace(self.settings, client)
        self.on_event = on_event
        self._current_name = "统筹"

    # ── 基础 ──────────────────────────────────────────────
    def _memory(self) -> Memory:
        return Memory("scriptAgent", self.ws.ensure_project()["id"], self.ws, self.settings, self.client)

    def _skill(self, key: str) -> str:
        return (SKILLS_DIR / SKILL_FILES[key]).read_text(encoding="utf-8")

    def _print_name(self, name: str):
        self._current_name = name
        if self.on_event:
            self.on_event("info", f"—— {name} ——")

    # ── 子Agent 执行器（对应 createSubAgent/runAgent）────────
    def _run_sub_agent(
        self,
        *,
        key: str,
        prompt: str,
        system: str,
        name: str,
        memory_key: str,
        tools: Optional[dict[str, Tool]] = None,
        messages: Optional[list[dict]] = None,
    ) -> str:
        self._print_name(name)
        msgs = messages or [{"role": "user", "content": prompt}]
        full_system = system
        response = run_agent(
            self.client,
            full_system,
            list(msgs),
            tools=tools or {},
            on_event=self.on_event,
        )
        if response.strip():
            self._memory().add(remove_all_xml_tags(response), role=memory_key, options={"name": name})
        # 工作区写入：解析子Agent输出中的约定 XML 标签
        applied = self.ws.apply_script_agent_xml(response)
        if applied.get("storySkeleton"):
            self.on_event and self.on_event("info", "故事骨架已写入工作区")
        if applied.get("adaptationStrategy"):
            self.on_event and self.on_event("info", "改编策略已写入工作区")
        if applied.get("scriptItem"):
            self.on_event and self.on_event("info", f"剧本已写入工作区（{applied['scriptItem']} 集）")
        self._print_name("统筹")
        return response

    def _make_sub_agent_tools(self) -> dict[str, Tool]:
        tools = make_script_agent_tools(self.ws, lambda m: self.on_event and self.on_event("info", m))

        prompt_input = {
            "type": "object",
            "properties": {"prompt": {"type": "string", "description": "交给子Agent的任务简约描述，100字以内"}},
            "required": ["prompt"],
        }
        agent = self

        def skeleton_tool(prompt: str):
            system = agent._skill("skeleton") + "\n你必须使用如下XML格式写入工作区：\n<storySkeleton>故事骨架内容</storySkeleton>"
            return agent._run_sub_agent(
                key="scriptAgent:storySkeletonAgent",
                prompt=prompt,
                system=system,
                name="编剧",
                memory_key="assistant:execution:storySkeleton",
                tools=tools,
                messages=[{"role": "user", "content": prompt + "\n你必须使用如下XML格式写入工作区：\n<storySkeleton>故事骨架内容</storySkeleton>"}],
            )

        def adaptation_tool(prompt: str):
            format_prompt = "\n你必须使用如下XML格式写入工作区：\n<adaptationStrategy>改编策略内容</adaptationStrategy>"
            system = agent._skill("adaptation") + format_prompt
            return agent._run_sub_agent(
                key="scriptAgent:adaptationStrategyAgent",
                prompt=prompt,
                system=system,
                name="编剧",
                memory_key="assistant:execution:adaptationStrategy",
                tools=tools,
                messages=[{"role": "user", "content": prompt + format_prompt}],
            )

        def script_tool(prompt: str):
            system = agent._skill("script")
            scripts = agent.ws.list_scripts()
            script_prompt = "## 可用剧本(ID:名称)\n" + ",".join(
                f"{s['id']}:{(s['name'] or '').replace(':', '').replace(',', '')}" for s in scripts
            ) + "\n"
            chapters = agent.ws.count_chapters()
            format_prompt = (
                "\n你必须使用如下XML格式写入工作区：\n"
                "XML不得添加任何额外标签<scriptItem name=\"剧本名称\">剧本内容</scriptItem>"
                "<scriptItem name=\"剧本名称\">剧本内容</scriptItem><scriptItem name=\"剧本名称\">剧本内容</scriptItem>"
            )
            return agent._run_sub_agent(
                key="scriptAgent:scriptAgent",
                prompt=prompt,
                system=system + format_prompt,
                name="编剧",
                memory_key="assistant:execution:script",
                tools=tools,
                messages=[
                    {"role": "assistant", "content": script_prompt + f"章节数量：{chapters}章"},
                    {"role": "user", "content": prompt + format_prompt},
                ],
            )

        def supervision_tool(prompt: str):
            return agent._run_sub_agent(
                key="scriptAgent:supervisionAgent",
                prompt=prompt,
                system=agent._skill("supervision"),
                name="编辑",
                memory_key="assistant:supervision",
                tools=tools,
            )

        return {
            "run_sub_agent_storySkeleton": Tool(
                name="run_sub_agent_storySkeleton",
                description="运行执行subAgent来完成故事骨架相关任务",
                parameters=prompt_input,
                execute=skeleton_tool,
            ),
            "run_sub_agent_adaptationStrategy": Tool(
                name="run_sub_agent_adaptationStrategy",
                description="运行执行subAgent来完成改编策略相关任务",
                parameters=prompt_input,
                execute=adaptation_tool,
            ),
            "run_sub_agent_script": Tool(
                name="run_sub_agent_script",
                description="运行执行subAgent来完成剧本相关任务",
                parameters=prompt_input,
                execute=script_tool,
            ),
            "run_supervision_agent": Tool(
                name="run_supervision_agent",
                description="运行监督层subAgent执行独立任务，完成后返回结果",
                parameters=prompt_input,
                execute=supervision_tool,
            ),
        }

    # ── 决策层（对应 runDecisionAI）──────────────────────────
    def chat(self, text: str) -> str:
        """用户向决策层发送一条消息，返回决策层最终回复。"""
        memory = self._memory()
        memory.add(text, role="user", options={"createTime": int(time.time() * 1000) - 1})

        self._print_name("统筹")
        prompt = self._skill("decision")
        mem = memory.build_mem_prompt(memory.get(text))
        project_info = self.ws.project_info_prompt()

        messages = [
            {"role": "system", "content": prompt},
            {"role": "assistant", "content": project_info + "\n" + mem},
            {"role": "user", "content": text},
        ]
        tools = {}
        tools.update(memory.get_tools())
        tools.update(make_script_agent_tools(self.ws, lambda m: self.on_event and self.on_event("info", m)))
        tools.update(self._make_sub_agent_tools())

        final = run_agent(self.client, prompt, messages, tools=tools, on_event=self.on_event)
        if final.strip():
            memory.add(remove_all_xml_tags(final), role="assistant:decision")
        print()
        return final
