"""Mock 冒烟测试：不调用真实 Agnes API，验证 agent 循环、工具、工作区、记忆、技能全链路。

场景：
1) ScriptAgent：用户请求 → 决策层调用 run_sub_agent_storySkeleton → 编剧返回
   <storySkeleton>…</storySkeleton> → 工作区 plan_data 落库。
2) productionAgent：决策层派发导演规划 → 执行导演写 <scriptPlan>；
   分镜面板写入子Agent 逐条调用 add_flowData_storyboard；分镜图生成子Agent 调用 generate_storyboard。
3) Memory / skills 工具基本行为。
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from drama_factory.agnes import AgnesClient
from drama_factory.config import Settings
from drama_factory.media import MediaPipeline
from drama_factory.production_agent import ProductionAgent
from drama_factory.script_agent import ScriptAgent
from drama_factory.workspace import Workspace


class FakeClient:
    """模拟 AgnesClient.chat：按预置脚本依次返回（先工具调用，后文本）。"""

    settings = Settings()

    def __init__(self, script: list[dict]):
        self.script = list(script)
        self.calls = []

    def chat(self, messages, tools=None, model=None, temperature=None, max_output_tokens=None, stream_callback=None):
        self.calls.append({"roles": [m["role"] for m in messages], "n_tools": len(tools or [])})
        if stream_callback:
            stream_callback("content", "…")
        step = self.script.pop(0)
        # 记录 system 头部，确认提示词被注入
        for m in messages:
            if m["role"] == "system":
                assert len(m["content"]) > 20, "system prompt 缺失"
        if step.get("tool"):
            return {
                "text": "",
                "reasoning": "",
                "tool_calls": [{"id": "call_1", "name": step["tool"], "arguments": json.dumps(step["args"], ensure_ascii=False)}],
                "usage": None,
            }
        return {"text": step["text"], "reasoning": "", "tool_calls": [], "usage": None}

    # MediaPipeline 需要
    def generate_image(self, prompt, reference_images=None, aspect_ratio=None, size=None):
        return b"\xff\xd8fakejpg"


def quiet(kind, text):
    if kind in ("tool_call", "info"):
        print(f"  [{kind}] {text[:120]}")


def main():
    tmp = Path(tempfile.mkdtemp())
    settings = Settings(workspace_db=str(tmp / "ws.db"))

    # ── 公共工作区 ──
    ws = Workspace(settings)
    ws.ensure_project()
    ws.import_novel("第一章 雪夜\n少年林玄在破庙拾得青云令，血滴其上，灵纹乍亮。\n第二章 入门\n林玄凭青云令拜入青云门，遭同门冷眼。", )
    ws.set_chapter_events({1: "林玄获得青云令", 2: "林玄入门受辱"})
    ws.insert_asset({"name": "林玄", "type": "role", "describe": "黑发少年主角"})
    ws.insert_asset({"name": "青云门大殿", "type": "scene", "describe": "巍峨大殿"})
    print("== 工作区就绪（2章，2资产）")

    # ── 1. ScriptAgent ──
    fake = FakeClient([
        {"tool": "run_sub_agent_storySkeleton", "args": {"prompt": "你是执行层Agent，请执行【故事骨架】任务。目标：按项目配置搭建2集骨架。"}},
        {"text": "<storySkeleton>### 故事核\n少年得青云令逆袭。</storySkeleton>\n故事骨架已保存，请在右侧工作台查看。"},
        {"text": "已确认项目参数，故事骨架已完成，是否进入改编策略阶段？"},
        {"text": "记忆摘要：用户确认2集配置，骨架已完成。"},
    ])
    script_agent = ScriptAgent(fake, settings, ws, on_event=quiet)
    reply = script_agent.chat("计划拆分为2集，每集2分钟，覆盖第1-2章，竖屏，爽剧风格，第2集起付费")
    assert ws.get_plan_value("storySkeleton"), "storySkeleton 未写入工作区"
    print("== ScriptAgent OK：骨架已入库，决策层回复：", reply[:40], "…")

    # ── 2. ProductionAgent：导演规划 ──
    fake2 = FakeClient([
        {"tool": "run_sub_agent_director_plan", "args": {"prompt": "你是执行层Agent，请执行【导演规划】任务。"}},
        {"text": "<scriptPlan>| Sc1 | 破庙·雪夜 | 2 | 40 | 4 | 压抑→惊喜 |</scriptPlan>\n导演规划已完成。"},
        {"text": "阶段1导演规划已完成，是否进入衍生资产分析？"},
        {"text": "记忆摘要：导演规划完成。"},
    ])
    media = MediaPipeline(ws, fake2, settings)
    prod_agent = ProductionAgent(fake2, settings, ws, media, on_event=quiet)
    prod_agent.chat("从头开始完整制作")
    assert ws.get_flow_text("scriptPlan"), "scriptPlan 未写入工作区"
    print("== ProductionAgent OK：拍摄计划已入库")

    # ── 3. 分镜面板写入（首位帧模式）→ add_flowData_storyboard ──
    ws.set_flow_text("storyboardTable", "## 场1：破殿 ｜ 参演角色：林玄\n| 1 | 林玄拾令 | 5 | 近景 | 缓推 | 无台词 | 风声 |")
    fake3 = FakeClient([
        {"tool": "run_sub_agent_storyboard_panel", "args": {"prompt": "以首位帧模式写入分镜面板"}},
        {"tool": "add_flowData_storyboard",
         "args": {"videoDesc": "承接上镜…| 1 | 林玄拾令 | 5 | 近景 | 缓推 | 无台词 | 风声 |",
                  "prompt": "@图1 为林玄角色 @图2 为青云门大殿场景, 【画面】…", "track": "1", "duration": 5,
                  "associateAssetsIds": [1, 2], "shouldGenerateImage": "true"}},
        {"text": "已完成分镜面板写入（首位帧模式）。"},
        {"text": "分镜面板已写入。"},
        {"text": "记忆摘要：分镜面板写入完成。"},
    ])
    media3 = MediaPipeline(ws, fake3, settings)
    prod3 = ProductionAgent(fake3, settings, ws, media3, on_event=quiet)
    prod3.chat("请以首位帧模式写入分镜面板")
    sb = ws.list_storyboards()[0]
    assert sb and sb["prompt"] and sb["duration"] == 5 and sb["should_generate_image"] == 1, "分镜面板写入失败"
    print(f"== 分镜面板 OK：ID={sb['id']} track={sb['track']} prompt长度={len(sb['prompt'])}")

    # ── 4. 分镜图生成（mock 生图）──
    fake4 = FakeClient([
        {"tool": "run_sub_agent_storyboard_gen", "args": {"prompt": "生成分镜图"}},
        {"tool": "generate_storyboard", "args": {"ids": [sb["id"]]}},
        # generate_storyboard_image 内部的图片提示词校验 Agent 与视觉质检 Agent
        # 会各消耗一次对话轮，故在工具执行路径上补足 mock 回复
        {"text": "FINAL_PROMPT: 单一画面提示词"},
        {"text": "PASS: true\nISSUES: 无"},
        {"text": "分镜图片生成已启动。"},
        {"text": "分镜图生成任务已派发。"},
        {"text": "记忆摘要：分镜图生成完成。"},
    ])
    # 给资产挂图，作为参考图
    ws.update_asset(1, image_path="a.jpg")
    media4 = MediaPipeline(ws, fake4, settings)
    prod4 = ProductionAgent(fake4, settings, ws, media4, on_event=quiet)
    prod4.chat("生成分镜图")
    sb2 = ws.get_storyboard(sb["id"])
    assert sb2["image_path"], "分镜图未保存"
    print(f"== 分镜图 OK：{sb2['image_path']}")

    # ── 5. 记忆 / 技能工具 ──
    mem = script_agent._memory()
    got = mem.get("青云令")
    assert got["shortTerm"] or got["summaries"] or got["rag"], "记忆为空"
    from drama_factory.skills import parse_frontmatter, create_skill_tools
    skill_md = "---\nname: t1\ndescription: >-\n  多行描述\n  第二行\n---\n正文内容"
    skill_file = tmp / "t1.md"
    skill_file.write_text(skill_md, encoding="utf-8")
    parsed = parse_frontmatter(skill_md)
    assert parsed["name"] == "t1" and "多行描述" in parsed["description"]
    tools, prompt = create_skill_tools([{"path": str(skill_file), **parsed}])
    r = tools["activate_skill"].execute(name="t1")
    assert "正文内容" in r["content"]
    r2 = tools["activate_skill"].execute(name="t1")
    assert r2.get("alreadyActive"), "重复激活未去重"
    print("== 记忆 / 技能工具 OK")

    print("\n全部冒烟测试通过 ✅")


if __name__ == "__main__":
    main()
