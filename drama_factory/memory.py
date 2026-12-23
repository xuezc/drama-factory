"""记忆系统（对应 drama_factory src/utils/agent/memory.ts）。

- 每条 message 存入项目文件 projects/{pid}/memories/memories.json，并计算向量用于 RAG。
- 每累计 messagesPerSummary 条未总结消息，用文本模型压缩为一条 summary。
- get() 返回 shortTerm（近期未总结消息）+ summaries（历史摘要）+ rag（向量召回）。
- deepRetrieve(keyword) 向量召回 summary → LLM 判断相关性 → 展开原始消息。
- get_tools() 提供 deepRetrieve 工具给决策层。

向量：默认本地字符 3-gram TF 余弦相似度（无外部依赖）；如安装了 sentence-transformers
则自动使用 all-MiniLM-L6-v2（与原版一致）。
"""
from __future__ import annotations

import json
import math
import re
import time
import uuid
from typing import TYPE_CHECKING, Optional

from .config import Settings
from .llm import Tool, simple_invoke

if TYPE_CHECKING:
    from .workspace import Workspace

# ── 向量实现 ────────────────────────────────────────────────

_ST_MODEL = None


def _st_embedding(text: str) -> Optional[list[float]]:
    global _ST_MODEL
    try:
        from sentence_transformers import SentenceTransformer  # type: ignore
    except ImportError:
        return None
    if _ST_MODEL is None:
        _ST_MODEL = SentenceTransformer("all-MiniLM-L6-v2")
    return [float(x) for x in _ST_MODEL.encode(text)]


def _ngram_embedding(text: str, dim: int = 512) -> list[float]:
    vec = [0.0] * dim
    t = re.sub(r"\s+", "", text)
    grams = [t[i : i + 3] for i in range(max(0, len(t) - 2))] or [t]
    for g in grams:
        vec[hash(g) % dim] += 1.0
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def get_embedding(text: str) -> list[float]:
    return _st_embedding(text) or _ngram_embedding(text)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


# ── Memory ─────────────────────────────────────────────────


class Memory:
    """Agent 对话记忆（文件存储：projects/{pid}/memories/memories.json）。

    isolation_key 沿用原版语义（一般为项目ID），同一项目的所有 Agent 共享记忆池。
    """

    def __init__(self, agent_type: str, isolation_key, ws: "Workspace", settings: Settings, client=None):
        self.agent_type = agent_type
        self.isolation_key = isolation_key
        self.ws = ws
        self.settings = settings
        self.client = client

    # 内部：项目记忆行的读写
    def _rows(self) -> list[dict]:
        return [r for r in self.ws.list_memories() if r.get("isolation_key") == self.isolation_key]

    def _save_all(self, rows: list[dict]):
        self.ws.save_memories(rows)

    def _summary_system(self) -> str:
        n = self.settings.summary_max_length
        return (
            "你是一个记忆压缩助手。请将以下多条记忆内容压缩为一段简洁的摘要，"
            f"不超过{n}个字符。只输出摘要内容，不要加任何前缀或解释。"
        )

    def generate_summary(self, contents: list[str]) -> str:
        joined = "\n".join(f"{i + 1}. {c}" for i, c in enumerate(contents))
        text = simple_invoke(self.client, self._summary_system(), joined)
        return text[: self.settings.summary_max_length]

    def judge_summary_relevance(self, keyword: str, summaries: list[dict]) -> list[str]:
        listing = "\n".join(f"[{s['id']}] {s['content']}" for s in summaries)
        system = (
            "你是一个信息检索助手。用户会给你一个关键词和一组摘要，请判断哪些摘要可能包含与关键词相关的详细信息。"
            '只返回相关摘要的id列表，用JSON数组格式，例如 ["id1","id2"]。不要解释。'
        )
        text = simple_invoke(self.client, system, f"关键词: {keyword}\n\n摘要列表:\n{listing}")
        try:
            ids = json.loads(text)
            if isinstance(ids, list):
                return [str(i) for i in ids]
        except json.JSONDecodeError:
            pass
        return []

    # 公开
    def add(self, content: str, role: str = "user", options: Optional[dict] = None):
        options = options or {}
        all_rows = self.ws.list_memories()
        all_rows.append({
            "id": str(uuid.uuid4()), "isolation_key": self.isolation_key,
            "type": "message", "role": role, "name": options.get("name"),
            "content": content, "embedding": json.dumps(get_embedding(content)),
            "related_message_ids": None, "summarized": 0,
            "create_time": options.get("create_time") or int(time.time() * 1000),
        })

        # 检查未总结消息数量
        unsummarized = sorted(
            (r for r in all_rows
             if r.get("isolation_key") == self.isolation_key and r["type"] == "message" and not r.get("summarized")),
            key=lambda r: r.get("create_time") or 0,
        )
        per = self.settings.messages_per_summary
        if len(unsummarized) >= per:
            batch = unsummarized[:per]
            batch_ids = [r["id"] for r in batch]
            summary = self.generate_summary([r["content"] for r in batch])
            all_rows.append({
                "id": str(uuid.uuid4()), "isolation_key": self.isolation_key,
                "type": "summary", "role": None, "name": None, "content": summary,
                "embedding": json.dumps(get_embedding(summary)),
                "related_message_ids": json.dumps(batch_ids), "summarized": 0,
                "create_time": int(time.time() * 1000),
            })
            by_id = {r["id"]: r for r in all_rows}
            for i in batch_ids:
                if i in by_id:
                    by_id[i]["summarized"] = 1
        self._save_all(all_rows)

    @staticmethod
    def _vector_search(rows: list[dict], query_embedding: list[float], limit: int) -> list[dict]:
        scored = []
        for r in rows:
            emb = json.loads(r.get("embedding") or "[]")
            scored.append({**r, "similarity": cosine_similarity(query_embedding, emb)})
        scored.sort(key=lambda x: -x["similarity"])
        return scored[:limit]

    def get(self, text: str) -> dict:
        s = self.settings
        rows = self._rows()
        unsummarized = sorted(
            (r for r in rows if r["type"] == "message" and not r.get("summarized")),
            key=lambda r: r.get("create_time") or 0,
        )
        short_term = list(reversed(unsummarized[-s.short_term_limit:]))

        summaries = sorted(
            (r for r in rows if r["type"] == "summary"),
            key=lambda r: r.get("create_time") or 0,
        )
        summaries = summaries[-s.summary_limit:]

        query_embedding = get_embedding(text)
        all_messages = [r for r in rows if r["type"] == "message"]
        rag = self._vector_search(all_messages, query_embedding, s.rag_limit)

        return {
            "shortTerm": short_term,
            "summaries": summaries,
            "rag": [{"id": r["id"], "content": r["content"], "similarity": r["similarity"]} for r in rag],
        }

    def deep_retrieve(self, keyword: str) -> list[dict]:
        limit = self.settings.summary_limit // 2 or 5
        query_embedding = get_embedding(keyword)
        all_summaries = [r for r in self._rows() if r["type"] == "summary"]
        top = self._vector_search(all_summaries, query_embedding, limit)
        if not top:
            return []
        relevant_ids = self.judge_summary_relevance(keyword, [{"id": s["id"], "content": s["content"]} for s in top])
        if not relevant_ids:
            return []
        message_ids = []
        for s in top:
            if s["id"] in relevant_ids:
                message_ids += json.loads(s.get("related_message_ids") or "[]")
        if not message_ids:
            return []
        by_id = {r["id"]: r for r in self.ws.list_memories()}
        rows = sorted(
            (by_id[i] for i in message_ids if i in by_id),
            key=lambda r: r.get("create_time") or 0,
        )
        return [{"id": r["id"], "content": r["content"], "createTime": r.get("create_time")} for r in rows]

    def build_mem_prompt(self, mem: dict) -> str:
        """对应 drama_factory 的 buildMemPrompt。"""
        memory_context = ""
        if mem["rag"]:
            memory_context += "[相关记忆]\n" + "\n".join(r["content"] for r in mem["rag"])
        if mem["summaries"]:
            if memory_context:
                memory_context += "\n\n"
            memory_context += "[历史摘要]\n" + "\n".join(
                f"{i + 1}. {s['content']}" for i, s in enumerate(mem["summaries"])
            )
        if mem["shortTerm"]:
            if memory_context:
                memory_context += "\n\n"
            memory_context += "[近期对话]\n" + "\n".join(
                f"{m['role']}: {m['content']}" for m in mem["shortTerm"]
            )
        return f"## Memory\n以下是你对用户的记忆，可作为参考但不要主动提及：\n{memory_context}"

    def get_tools(self) -> dict[str, Tool]:
        memory = self

        def deep_retrieve(keyword: str):
            results = memory.deep_retrieve(keyword)
            if not results:
                return {"found": False, "message": "未找到相关记忆"}
            return {"found": True, "memories": [r["content"] for r in results]}

        deep_retrieve.__doc__ = "深度检索记忆"
        return {
            "deepRetrieve": Tool(
                name="deepRetrieve",
                description="深度检索记忆：当你需要回忆与某个关键词相关的详细历史信息时使用此工具",
                parameters={
                    "type": "object",
                    "properties": {"keyword": {"type": "string", "description": "要检索的关键词"}},
                    "required": ["keyword"],
                },
                execute=deep_retrieve,
            )
        }
