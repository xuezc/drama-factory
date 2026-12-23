"""视频制作 Agent（对应 drama_factory src/agents/productionAgent/）。

- 决策层（视频策划）：production_agent_decision.md，六阶段流水线派发。
- 执行子Agent（执行导演）：导演规划 / 衍生资产分析 / 衍生资产生成 / 分镜表 /
  分镜面板写入（纯文本多参模式 / 首位帧模式）/ 分镜图生成。
- 监督层（监制）：production_agent_supervision.md。
- 子Agent 通过 activate_skill 加载画风/题材/通用技法技能。
- 工作区写入：<scriptPlan> / <storyboardTable> 由 XML 解析入库；
  分镜面板通过 add_flowData_storyboard 工具逐条写入。
"""
from __future__ import annotations

import time
from typing import Callable, Optional

from .agnes import AgnesClient
from .config import SKILLS_DIR, Settings
from .llm import Tool, run_agent
from .media import MediaPipeline
from .memory import Memory
from .skills import create_skill_tools, load_skill_files, scan_skills
from .workspace import Workspace, make_production_agent_tools, remove_all_xml_tags

SKILL_FILES = {
    "decision": "production_agent_decision.md",
    "supervision": "production_agent_supervision.md",
    "derive_assets": "production_execution_derive_assets.md",
    "generate_assets": "production_execution_generate_assets.md",
    "director_plan": "production_execution_director_plan.md",
    "storyboard_gen": "production_execution_storyboard_gen.md",
    "storyboard_panel": "production_execution_storyboard_panel.md",
    "storyboard_table": "production_execution_storyboard_table.md",
}


class ProductionAgent:
    def __init__(
        self,
        client: AgnesClient,
        settings: Optional[Settings] = None,
        ws: Optional[Workspace] = None,
        media: Optional[MediaPipeline] = None,
        on_event: Optional[Callable[[str, str], None]] = None,
    ):
        self.client = client
        self.settings = settings or client.settings
        self.ws = ws or Workspace(self.settings, client)
        self.media = media or MediaPipeline(self.ws, client, self.settings)
        self.on_event = on_event

    def _memory(self) -> Memory:
        return Memory("productionAgent", self.ws.ensure_project()["id"], self.ws, self.settings, self.client)

    def _skill(self, key: str) -> str:
        return (SKILLS_DIR / SKILL_FILES[key]).read_text(encoding="utf-8")

    def _print_name(self, name: str):
        if self.on_event:
            self.on_event("info", f"—— {name} ——")

    # ── 技能集（对应 createArtSkills / useProductionSkills）──
    def _create_art_skills(self):
        project = self.ws.ensure_project()
        art_glob = str(SKILLS_DIR / "art_skills" / project["art_style"] / "driector_skills" / "*.md")
        story_glob = str(SKILLS_DIR / "story_skills" / project["story_style"] / "driector_skills" / "*.md")
        skills = load_skill_files(scan_skills(art_glob) + scan_skills(story_glob))
        return create_skill_tools(skills)

    def _use_production_skills(self):
        project = self.ws.ensure_project()
        art_glob = str(SKILLS_DIR / "art_skills" / project["art_style"] / "driector_skills" / "*.md")
        story_glob = str(SKILLS_DIR / "story_skills" / project["story_style"] / "driector_skills" / "*.md")
        prod_glob = str(SKILLS_DIR / "production_skills" / "*.md")
        skills = load_skill_files(scan_skills(art_glob) + scan_skills(story_glob) + scan_skills(prod_glob))
        return create_skill_tools(skills)

    # ── 子Agent 执行器 ────────────────────────────────────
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
        response = run_agent(
            self.client,
            system,
            list(messages or [{"role": "user", "content": prompt}]),
            tools=tools or {},
            on_event=self.on_event,
        )
        if response.strip():
            self._memory().add(remove_all_xml_tags(response), role=memory_key, options={"name": name})
        applied = self.ws.apply_production_agent_xml(response)
        if applied.get("scriptPlan"):
            self.on_event and self.on_event("info", "拍摄计划已写入工作区")
        if applied.get("storyboardTable"):
            self.on_event and self.on_event("info", "分镜表已写入工作区")
        return response

    def _make_sub_agent_tools(self) -> dict[str, Tool]:
        ws_tools = make_production_agent_tools(self.ws, self.media, lambda m: self.on_event and self.on_event("info", m))
        agent = self
        prompt_input = {
            "type": "object",
            "properties": {"prompt": {"type": "string", "description": "交给子Agent的任务简约描述，100字以内"}},
            "required": ["prompt"],
        }

        def derive_assets_tool(prompt: str):
            art_tools, art_prompt = agent._create_art_skills()
            model_info = agent.ws.model_info_prompt()
            tools = {**ws_tools, "activate_skill": art_tools["activate_skill"], "read_skill_file": art_tools["read_skill_file"]}
            return agent._run_sub_agent(
                key="productionAgent:deriveAssetsAgent",
                prompt=prompt,
                system=agent._skill("derive_assets"),
                name="执行导演",
                memory_key="assistant:execution",
                tools=tools,
                messages=[
                    {"role": "assistant", "content": art_prompt + f"\n{model_info}"},
                    {"role": "user", "content": prompt},
                ],
            )

        def generate_assets_tool(prompt: str):
            art_tools, art_prompt = agent._create_art_skills()
            model_info = agent.ws.model_info_prompt()
            tools = {**ws_tools, "activate_skill": art_tools["activate_skill"], "read_skill_file": art_tools["read_skill_file"]}
            return agent._run_sub_agent(
                key="productionAgent:generateAssetsAgent",
                prompt=prompt,
                system=agent._skill("generate_assets"),
                name="执行导演",
                memory_key="assistant:execution",
                tools=tools,
                messages=[
                    {"role": "assistant", "content": art_prompt + f"\n{model_info}"},
                    {"role": "user", "content": prompt},
                ],
            )

        def director_plan_tool(prompt: str):
            art_tools, art_prompt = agent._create_art_skills()
            model_info = agent.ws.model_info_prompt()
            add_prompt = "\n你必须使用如下XML格式写入工作区：\n```\n<scriptPlan>内容</scriptPlan>\n```"
            tools = {**ws_tools, "activate_skill": art_tools["activate_skill"], "read_skill_file": art_tools["read_skill_file"]}
            return agent._run_sub_agent(
                key="productionAgent:directorPlanAgent",
                prompt=prompt,
                system=agent._skill("director_plan") + add_prompt,
                name="执行导演",
                memory_key="assistant:execution",
                tools=tools,
                messages=[
                    {"role": "assistant", "content": art_prompt + f"\n{model_info}"},
                    {"role": "user", "content": prompt + add_prompt},
                ],
            )

        def storyboard_gen_tool(prompt: str):
            art_tools, art_prompt = agent._create_art_skills()
            model_info = agent.ws.model_info_prompt()
            tools = {**ws_tools, "activate_skill": art_tools["activate_skill"], "read_skill_file": art_tools["read_skill_file"]}
            return agent._run_sub_agent(
                key="productionAgent:storyboardGenAgent",
                prompt=prompt,
                system=agent._skill("storyboard_gen"),
                name="执行导演",
                memory_key="assistant:execution",
                tools=tools,
                messages=[
                    {"role": "assistant", "content": art_prompt + f"\n{model_info}"},
                    {"role": "user", "content": prompt},
                ],
            )

        def storyboard_panel_tool(prompt: str):
            prod_tools, prod_prompt = agent._use_production_skills()
            model_info = agent.ws.model_info_prompt()
            add_prompt = (
                "\n你必须使用如下XML格式写入工作区：\n```\n"
                "<storyboardItem videoDesc='视频描述' prompt=提示词内容 track='分组' "
                "shouldGenerateImage='true/false' duration='视频推荐时间' "
                "associateAssetsIds='[该分镜所需的资产ID列表]'></storyboardItem>\n```"
            )
            tools = {**ws_tools, "activate_skill": prod_tools["activate_skill"], "read_skill_file": prod_tools["read_skill_file"]}
            return agent._run_sub_agent(
                key="productionAgent:storyboardPanelAgent",
                prompt=prompt,
                system=agent._skill("storyboard_panel") + add_prompt,
                name="执行导演",
                memory_key="assistant:execution",
                tools=tools,
                messages=[
                    {"role": "assistant", "content": prod_prompt + f"\n{model_info}"},
                    {"role": "user", "content": prompt + add_prompt},
                ],
            )

        def storyboard_table_tool(prompt: str):
            prod_tools, prod_prompt = agent._use_production_skills()
            model_info = agent.ws.model_info_prompt()
            add_prompt = "\n你必须使用如下XML格式写入工作区：\n```\n<storyboardTable>内容</storyboardTable>\n```"
            tools = {**ws_tools, "activate_skill": prod_tools["activate_skill"], "read_skill_file": prod_tools["read_skill_file"]}
            return agent._run_sub_agent(
                key="productionAgent:storyboardTableAgent",
                prompt=prompt,
                system=agent._skill("storyboard_table") + add_prompt,
                name="执行导演",
                memory_key="assistant:execution",
                tools=tools,
                messages=[
                    {"role": "assistant", "content": prod_prompt + f"\n{model_info}"},
                    {"role": "user", "content": prompt + add_prompt},
                ],
            )

        def supervision_tool(prompt: str):
            return agent._run_sub_agent(
                key="productionAgent:supervisionAgent",
                prompt=prompt,
                system=agent._skill("supervision"),
                name="监制",
                memory_key="assistant:supervision",
                tools=ws_tools,
            )

        return {
            "run_sub_agent_derive_assets": Tool(
                name="run_sub_agent_derive_assets",
                description="运行执行subAgent来完成衍生资产分析与信息写入相关任务",
                parameters=prompt_input,
                execute=derive_assets_tool,
            ),
            "run_sub_agent_generate_assets": Tool(
                name="run_sub_agent_generate_assets",
                description="运行执行subAgent来完成衍生资产图片生成相关任务",
                parameters=prompt_input,
                execute=generate_assets_tool,
            ),
            "run_sub_agent_director_plan": Tool(
                name="run_sub_agent_director_plan",
                description="运行执行subAgent来完成导演规划相关任务",
                parameters=prompt_input,
                execute=director_plan_tool,
            ),
            "run_sub_agent_storyboard_gen": Tool(
                name="run_sub_agent_storyboard_gen",
                description="运行执行subAgent来完成分镜图生成相关任务",
                parameters=prompt_input,
                execute=storyboard_gen_tool,
            ),
            "run_sub_agent_storyboard_panel": Tool(
                name="run_sub_agent_storyboard_panel",
                description="运行执行subAgent来完成分镜面板写入相关任务",
                parameters=prompt_input,
                execute=storyboard_panel_tool,
            ),
            "run_sub_agent_storyboard_table": Tool(
                name="run_sub_agent_storyboard_table",
                description="运行执行subAgent来完成分镜表构建相关任务",
                parameters=prompt_input,
                execute=storyboard_table_tool,
            ),
            "run_sub_agent_supervision": Tool(
                name="run_sub_agent_supervision",
                description="运行监督层subAgent执行独立任务，完成后返回结果",
                parameters=prompt_input,
                execute=supervision_tool,
            ),
        }

    # ── 决策层（对应 runDecisionAI）──────────────────────────
    def chat(self, text: str) -> str:
        memory = self._memory()
        memory.add(text, role="user", options={"createTime": int(time.time() * 1000)})

        self._print_name("视频策划")
        prompt = self._skill("decision")
        mem = memory.build_mem_prompt(memory.get(text))
        model_info = self.ws.model_info_prompt()

        messages = [
            {"role": "system", "content": prompt},
            {"role": "assistant", "content": mem + "\n" + model_info},
            {"role": "user", "content": text},
        ]
        tools = {}
        tools.update(memory.get_tools())
        tools.update(make_production_agent_tools(self.ws, self.media, lambda m: self.on_event and self.on_event("info", m)))
        tools.update(self._make_sub_agent_tools())

        final = run_agent(self.client, prompt, messages, tools=tools, on_event=self.on_event)
        if final.strip():
            memory.add(remove_all_xml_tags(final), role="assistant:decision")
        print()
        return final
