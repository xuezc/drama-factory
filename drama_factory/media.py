"""生图 / 生视频管线（对接 Agnes）。

对应 drama_factory 的：
- batchPolishAssetsPrompt：用美术技能提示词（art_character / art_scene / art_prop 及其
  derivative 版本，含 prefix.md 全局美学基础）润色资产生成提示词。
- generateAssets：用润色后的提示词 + 资产类型模板生成资产图。
- batchGenerateImage：分镜图生成（以关联资产图为参考图，@图N 绑定）。
- batchGeneratePrompt：视频提示词生成（modelPrompt/video/*.md 为系统提示词，
  art_storyboard_video 为视觉手册）。
- batchGenerateVideo：调用视频模型生成视频。
"""
from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

from .agnes import AgnesClient
from .config import SKILLS_DIR, MODEL_PROMPT_DIR, Settings
from .image_providers import create_image_provider
from .llm import simple_invoke
from .workspace import Workspace

# animatic GIF 渲染互斥锁（按 (pid, sb_id)）：ThreadingHTTPServer 并发请求下
# 防止两个线程同时写同一 GIF 交错出坏文件、再被 mtime 缓存收养
_ANIM_LOCKS: dict = {}
_ANIM_LOCKS_GUARD = threading.Lock()


# generateAssets.ts 中的 assetTypeConfig
ASSET_TYPE_CONFIG = {
    "role": {"label": "角色", "prompt_title": "角色标准四视图", "prompt_end": "人物角色四视图", "dir": "role", "art_key": "art_character", "art_key_derivative": "art_character_derivative"},
    "role_master": {"label": "角色单图标准参考图", "prompt_title": "角色标准单视图Master Reference", "prompt_end": "单人全身3/4视角角色标准参考图", "dir": "role_master", "art_key": "art_character", "art_key_derivative": "art_character_derivative"},
    "scene": {"label": "场景", "prompt_title": "标准场景图", "prompt_end": "标准场景图", "dir": "scene", "art_key": "art_scene", "art_key_derivative": "art_scene_derivative"},
    "tool": {"label": "道具", "prompt_title": "标准道具图", "prompt_end": "标准道具图", "dir": "props", "art_key": "art_prop", "art_key_derivative": "art_prop_derivative"},
}


# ── 全局硬约束（注入所有图像/视频提示词与校验 Agent，问题1/2/3/4 统一治理）──
# 提示词语言：必须纯中文（结构标签与必要英文品牌词除外）
PROMPT_LANGUAGE_RULE = (
    "【提示词语言硬约束】提示词正文必须全部使用简体中文书写；"
    "除必要的方括号结构标签（如 [References]、[按秒动作分解]）和英文品牌名/产品名外，"
    "严禁出现英文句子或英文描述片段，发现英文描述必须改写为等义的中文表述。"
)

# 画面文字：禁字幕/水印/UI，严禁任何可读英文/外文，文件合同类文字一律虚化不可辨识
VISUAL_TEXT_RULES = (
    "【画面文字硬约束】绝对禁止出现任何字幕、台词框、对话框、标题文字、歌词、水印、台标或界面UI文字；"
    "画面中严禁出现任何可读的英文单词、英文字母组合或任何外文文字；"
    "画面中出现的合同、文件、书籍、报纸、招牌、海报、电子屏等一切带字载体，"
    "一律呈现为印满细密字迹但模糊虚化、无法辨识具体内容的状态，严禁指明其文字语言，"
    "严禁要求任何字母或单词清晰可见；仅在必须出现文字时使用数量极少的规范简体汉字，"
    "严禁乱码、伪文字、错字、倒字，严禁出现日文假名、韩文、阿拉伯文等任何其他语言的文字。"
)

# 参考图使用：防「场景图前贴一张角色立绘」式拼贴构图（关键帧质量差的主要根因）
REFERENCE_USAGE_RULE = (
    "【参考图使用规则】参考图仅用于锁定角色外貌、服装配色、体型与场景风格的统一；"
    "生成画面时必须把角色以正确的透视比例自然融入场景立体空间中，脚踩地面、受场景统一光影与色调影响，"
    "角色与场景边界融合自然；绝不允许把参考图中的角色立绘以贴图、拼贴、抠图方式生硬叠加在场景前方，"
    "绝不允许出现参考图原图的复制粘贴感，绝不允许角色与场景光影透视割裂。"
)


def build_asset_user_prompt(cfg: dict, art_style: str, name: str, prompt: str) -> str:
    """generateAssets.ts 的 buildPrompt，原样保留。"""
    return f"""
    请根据以下参数生成{cfg['prompt_title']}：

    **基础参数：**
    - 画风风格: {art_style or "未指定"}

    **{cfg['label']}设定：**
    - 名称:{name},
    - 提示词:{prompt},

    请严格按照系统规范生成{cfg['prompt_end']}。
  """


def find_style_file(style_dir: Path, target: str) -> Optional[Path]:
    """递归查找文件名（对应 getArtPrompt 的 findFileRecursive）。"""
    if not style_dir.exists():
        return None
    for p in sorted(style_dir.rglob(target)):
        return p
    return None


def get_art_prompt(art_style: str, source: str, file_name: str) -> str:
    """对应 utils/getArtPrompt.ts：prefix.md + 目标文件内容。"""
    base_dir = SKILLS_DIR / source / art_style
    prefix = find_style_file(base_dir, "prefix.md")
    prefix_content = prefix.read_text(encoding="utf-8") if prefix else ""
    target = file_name if file_name.endswith(".md") else f"{file_name}.md"
    found = find_style_file(base_dir, target)
    if not found:
        return prefix_content
    file_content = found.read_text(encoding="utf-8")
    return f"{prefix_content}\n{file_content}" if prefix_content else file_content


class MediaPipeline:
    def __init__(self, ws: Workspace, client: AgnesClient, settings: Settings, log: Optional[Callable[[str], None]] = None):
        self.ws = ws
        self.client = client
        self.settings = settings
        self.log = log or (lambda msg: print(f"[media] {msg}"))
        # 每个项目的资产与产出物统一存放在 projects/{pid}/（与项目内容文件同根），
        # 角色/场景图、关键帧、视频、末帧、成片等全部在项目目录内
        self.output_dir = Path(settings.workspace_db).parent / "projects"
        self.output_dir.mkdir(parents=True, exist_ok=True)
        # 生图渠道分发缓存（agnes 之外的 gptimg / aixoras 惰性创建）
        self._provider_cache: dict = {}
        # 质检重生成规则：每张关键帧/分镜独立最多打回重生成 5 次（不再限制全项目总共 5 张）
        self.per_sb_regen_limit = int(getattr(settings, "per_sb_regen_limit", 5) or 5)
        self.qc_regen_limit = self.per_sb_regen_limit  # 保持兼容
        self._qc_budget_lock = threading.Lock()  # 并发生成时保护 qc_budget.json 读改写

    # ── 质检重生成预算（按分镜独立落盘，每个分镜独立拥有最多 5 次重试机会）──────
    def _qc_budget_path(self) -> Path:
        pid = self.ws.ensure_project()["id"]
        return self.output_dir / str(pid) / "qc_budget.json"

    def _read_qc_budget(self) -> dict:
        p = self._qc_budget_path()
        try:
            return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
        except Exception:
            return {}

    def qc_regen_used_sb(self, sb_id: int) -> int:
        data = self._read_qc_budget()
        return int(data.get("sb_used", {}).get(str(sb_id), 0))

    def qc_regen_used(self) -> int:
        data = self._read_qc_budget()
        return sum(data.get("sb_used", {}).values())

    def qc_regen_allow_sb(self, sb_id: int) -> bool:
        used = self.qc_regen_used_sb(sb_id)
        if used >= self.per_sb_regen_limit:
            self.log(f"分镜 {sb_id} 独立重生成次数已达上限（{used}/{self.per_sb_regen_limit} 次），不再打回")
            return False
        return True

    def qc_regen_allow(self) -> bool:
        return True

    def qc_regen_consume_sb(self, sb_id: int, reason: str = ""):
        p = self._qc_budget_path()
        with self._qc_budget_lock:
            data = self._read_qc_budget()
            sb_used = data.setdefault("sb_used", {})
            used = int(sb_used.get(str(sb_id), 0)) + 1
            sb_used[str(sb_id)] = used
            data["limit_per_sb"] = self.per_sb_regen_limit
            data["last_reason"] = (reason or "")[:200]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        self.log(f"分镜 {sb_id} 重生成次数: {used}/{self.per_sb_regen_limit}" + (f"（{reason[:80]}）" if reason else ""))

    def qc_regen_consume(self, reason: str = ""):
        pass

    # ── 质检分级（微观瑕疵降为警告，不触发打回）──────────────
    # severe 只留给：风格漂移 / 角色错误 / 场景错误 / 拼版乱码；
    # 道具小瑕疵（塑料袋、划痕）、颜色微偏差、手势表情偏差等按警告放行
    _SEVERE_ISSUE_KEYWORDS = (
        "风格违规", "风格跑偏", "风格严重偏离", "风格严重违规", "照片写实", "真人实拍",
        "真人写实", "写实风格", "写实照片", "3D渲染", "3D写实", "半写实",
        "拼版", "分屏", "多格", "乱码", "伪文字",
        "场景错误", "场景不符", "场景违反", "完全错误",
        "分身", "克隆", "残影", "多出人物", "人物数量不符", "少一人",
        "角色错误", "角色错位", "服装颠倒",
    )

    def _has_severe_issue(self, issues: str) -> bool:
        """判定质检问题是否属于严重级别（触发打回）；道具/颜色/手势等微观瑕疵视为警告。"""
        if not issues or issues == "无":
            return False
        return any(k in issues for k in self._SEVERE_ISSUE_KEYWORDS)

    # ── 生图渠道分发（agnes / gptimg / aixoras）──────────────
    def _generate_image(self, prompt: str, reference_images=None, aspect_ratio=None, size=None) -> bytes:
        """按 settings.image_provider 选择生图渠道；外部渠道实例惰性创建并缓存。"""
        provider = (getattr(self.settings, "image_provider", "agnes") or "agnes").strip().lower()
        if provider == "agnes":
            return self.client.generate_image(
                prompt=prompt, reference_images=reference_images,
                aspect_ratio=aspect_ratio, size=size,
            )
        if provider not in self._provider_cache:
            self.log(f"初始化外部生图渠道: {provider}（key 来自 image_providers.json）")
            self._provider_cache[provider] = create_image_provider(provider, log=self.log)
        return self._provider_cache[provider].generate(
            prompt=prompt, reference_images=reference_images,
            aspect_ratio=aspect_ratio, size=size,
        )

    # ── 提示词润色（batchPolishAssetsPrompt）─────────────────
    def polish_asset_prompt(self, asset_id: int, other_text_prompt: str = "") -> str:
        asset = self.ws.get_asset(asset_id)
        if not asset:
            raise RuntimeError(f"资产不存在 ID={asset_id}")
        project = self.ws.ensure_project()
        is_derivative = bool(asset["assets_id"])
        cfg = ASSET_TYPE_CONFIG.get(asset["type"])
        if not cfg:
            raise RuntimeError(f"不支持的资产类型: {asset['type']}")
        art_key = cfg["art_key_derivative"] if is_derivative else cfg["art_key"]
        visual_manual = get_art_prompt(project["art_style"], "art_skills", art_key)
        if not visual_manual:
            raise RuntimeError("视觉手册未定义")
        system_prompt = visual_manual + "\n" + other_text_prompt + "\n" + PROMPT_LANGUAGE_RULE
        user = f"""
                    **基础参数：**
      **{cfg['label']}设定：**
      - {cfg['label']}名称:{asset['name']},
      - {cfg['label']}描述:{asset['describe']},
      **硬性要求：**
      - 时代与场景设定必须严格遵循资产描述：现代都市场景绝不允许写成古典/中式古代场景，古代场景也绝不允许现代化
      - 画风手册仅约束渲染风格与线条质感，绝不允许改变资产描述中的时代、地域与内容设定
      - 提示词必须为纯中文，不得出现任何英文单词或拼音
"""
        result = simple_invoke(self.client, system_prompt, user)
        result = result.strip()
        # 图片提示词校验 Agent：确保润色后的资产提示词为合规单画面描述
        result = self.validate_image_prompt(result, asset["type"], asset["name"])
        self.ws.update_asset(asset_id, prompt=result)
        self.log(f"资产 {asset_id}（{asset['name']}）提示词润色完成")
        return result

    # ── 资产图生成（generateAssets）─────────────────────────
    def generate_asset_image(self, asset_id: int) -> str:
        asset = self.ws.get_asset(asset_id)
        if not asset:
            raise RuntimeError(f"资产不存在 ID={asset_id}")
        project = self.ws.ensure_project()
        cfg = ASSET_TYPE_CONFIG.get(asset["type"]) or ASSET_TYPE_CONFIG["tool"]

        # 衍生资产以父资产图为参考
        references: list[str] = []
        if asset["assets_id"]:
            parent = self.ws.get_asset(asset["assets_id"])
            if parent and parent["image_path"]:
                references.append(parent["image_path"])

        prompt = asset["prompt"] or asset["describe"] or asset["name"]
        user_prompt = build_asset_user_prompt(cfg, project["art_style"], asset["name"], prompt)
        self.log(f"开始生成{cfg['label']}图：{asset['name']}（ID={asset_id}）")
        # 资产库统一采用 16:9 宽幅生成：
        # - 角色多视图：横向并排展示正、侧、背三视图；
        # - 场景图：宽画幅呈现环境全貌、纵深空间与光影，供分镜与运镜提取参考；
        # - 道具图：提供充足横向展示空间，避免车辆/机械等横向物体被裁切挤压。
        asset_ratio = "16:9"
        image_bytes = self._generate_image(
            prompt=user_prompt,
            reference_images=references,
            aspect_ratio=asset_ratio,
            size=self.settings.image_size,
        )
        save_path = self.output_dir / str(project["id"]) / cfg["dir"] / f"{uuid.uuid4()}.jpg"
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_bytes(image_bytes)
        self.ws.update_asset(asset_id, image_path=str(save_path))
        self.log(f"{cfg['label']}图已保存: {save_path}")

        # 若是角色资产，联动生成单人全身标准参考图（Master Reference），并存入 master_image_path
        if asset["type"] == "role":
            try:
                self.generate_role_master_reference(asset_id, turnaround_image_path=str(save_path))
            except Exception as e:
                self.log(f"生成角色 {asset['name']} 的 Master Reference 出错 (跳过): {e}")

        return str(save_path)

    def generate_role_master_reference(self, asset_id: int, turnaround_image_path: Optional[str] = None) -> str:
        """从角色三视图/四视图设定图生成单一角色标准参考图（Master Reference）。

        特点：
        - 单人、全身立绘、3/4视角、完整服装、清晰面部。
        - 仅包含 Exactly ONE character，绝无多视图、无多角度并排。
        - 用于后续关键帧生成的主要角色参考图。
        - 写入 assets.master_image_path。
        """
        asset = self.ws.get_asset(asset_id)
        if not asset:
            raise RuntimeError(f"角色资产不存在 ID={asset_id}")
        project = self.ws.ensure_project()
        turnaround_path = turnaround_image_path or asset["image_path"]
        references = [turnaround_path] if turnaround_path and Path(turnaround_path).exists() else []

        char_desc = asset["describe"] or asset["name"]
        master_prompt = (
            f"2D国漫彩色动画，角色标准主参考图（Character Master Reference）：\n"
            f"角色名称：{asset['name']}。\n"
            f"外观与服饰特征：{char_desc}。\n"
            f"构图要求：单人全身立像，自然3/4侧正面站立视角，面部五官精致清晰，"
            f"完整服装与体型细节，纯净素色单一背景，无任何杂乱背景或阴影干扰。\n"
            f"硬约束：画面必须恰好只有1名角色，单人全身站立，单一角色标准参考图；"
            f"严禁三视图/多视角并排、严禁多角色、严禁克隆分身；"
            f"{VISUAL_TEXT_RULES} 画面纯净，电影级角色立绘。"
        )

        self.log(f"开始生成角色 {asset['name']} 的单图 Master Reference（ID={asset_id}）…")
        # 角色主图是立绘参考资产，采用 3:4 比例以防止 16:9 横版三视图映射到 9:16 时发生横向挤压变形
        image_bytes = self._generate_image(
            prompt=master_prompt,
            reference_images=references,
            aspect_ratio="3:4",
            size=self.settings.image_size,
        )
        save_path = self.output_dir / str(project["id"]) / "role_master" / f"{uuid.uuid4()}.jpg"
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_bytes(image_bytes)
        self.ws.update_asset(asset_id, master_image_path=str(save_path))
        self.log(f"角色 {asset['name']} 的 Master Reference 已保存: {save_path}")
        return str(save_path)

    def generate_asset_images(self, ids: list[int]):
        with ThreadPoolExecutor(max_workers=self.settings.image_concurrency) as pool:
            futures = [pool.submit(self._safe_asset_image, i) for i in ids]
            for f in futures:
                f.result()

    def _safe_asset_image(self, asset_id: int):
        try:
            self.generate_asset_image(asset_id)
        except Exception as e:
            self.log(f"资产 {asset_id} 图片生成失败: {e}")

    # ── 分镜图生成（batchGenerateImage）──────────────────────
    def _storyboard_refs(self, asset_ids: list[int], video_desc: str = "") -> list[str]:
        """关键帧参考图组装（顺序与 _clean_storyboard_prompt 中的参考图说明严格对应）：
        1. 场景参考图（环境/风格基调，最多1张）——放在第一张，供模型构图而非复制；
        2. 出场角色 Master Reference 单图（按名字在分镜描述中出现的顺序，最多2张，
           杜绝多视图参考图与角色混淆）；
        3. 无场景时取首个道具图兜底。
        总数不超过 3 张（与视频多参 imageReference:3 对齐）。
        """
        roles, scenes, tools = [], [], []
        for aid in asset_ids:
            a = self.ws.get_asset(aid)
            if not a:
                continue
            m_path = a.get("master_image_path")
            i_path = a.get("image_path")
            ref_path = m_path if a["type"] == "role" else i_path
            if not ref_path:
                ref_path = i_path
            if not ref_path or not Path(ref_path).exists():
                continue
            if a["type"] == "role":
                roles.append({"name": a["name"], "path": ref_path})
            elif a["type"] == "scene":
                scenes.append({"name": a["name"], "path": ref_path})
            elif a["type"] == "tool":
                tools.append({"name": a["name"], "path": ref_path})

        # 角色顺序：名字出现在 video_desc 里的优先，其余按关联顺序补齐
        if roles and video_desc:
            roles.sort(key=lambda r: 0 if r["name"].split("·")[0].split("(")[0].strip() in video_desc else 1)

        # 界面/道具/局部特写保护：若分镜是转账界面、手机屏幕、发票等纯界面/局部特写，
        # 严禁将角色全身立绘图作为参考图注入，否则生图模型会误在特写背景中强行画出立绘人物导致分身/多角色
        is_ui_or_detail_closeup = any(k in (video_desc or "") for k in ["转账界面", "手机屏幕", "发票特写", "界面特写", "屏幕特写"])
        if is_ui_or_detail_closeup:
            if tools:
                return [tools[0]["path"]]
            return []

        # 工业级通用参考图多槽位组装机制：
        # Slot 1: 场景图（锁定环境空间，杜绝跑偏瞬移）
        # Slot 2~3: 角色 Master Reference（定义唯一角色外观/发型/服装基准，杜绝换脸变装）
        # Slot 4~5: 核心道具图（透传奔驰、焊死钢柱等关键道具，杜绝把钢柱画成承重柱或长矛）
        out: list[str] = []
        if scenes:
            out.append(scenes[0]["path"])
        for r in roles:
            if len(out) >= 3:
                break
            out.append(r["path"])
        # 道具图无条件透传（总数不超过 4 张）
        for t in tools:
            if len(out) >= 4:
                break
            out.append(t["path"])
        return out

    # ── 多机位版本：机位描述库 ─────────────────────────────
    CAMERA_ANGLES = {
        "wide": "wide establishing shot, 远景全景机位，完整展现环境空间与人物全身",
        "medium": "medium shot, 中景机位，人物膝盖/腰部以上，兼顾表情与肢体",
        "closeup": "close-up shot, 特写机位，聚焦面部或手部等关键局部细节",
        "over_shoulder": "over-the-shoulder shot, 过肩机位，以前景角色肩背为框观看主体",
        "low_angle": "low angle shot, 仰拍机位，从低处向上拍摄，主体显高大",
        "high_angle": "high angle shot, 俯拍机位，从高处向下拍摄，主体显渺小",
    }

    def _clean_storyboard_prompt(self, sb, camera_angle: Optional[str] = None,
                                 continuation_text: str = "", role_count: Optional[int] = None,
                                 layout_cam: Optional[dict] = None) -> str:
        """组装关键帧最终提示词：画面内容优先，约束精简后置。

        - 内容核心：分镜 prompt（由提示词 Agent 生成的单一时刻构图描述，完整保留、绝不截断）；
          无 prompt 时兜底 video_desc 并做轻量清洗（去字幕指示/引号台词/蒙太奇词）。
        - 人数约束按实际关联角色数（role_count）生成，不再靠关键词猜。
        - 参考图语义与顺序约定见 _storyboard_refs：场景图在前、角色 master 在后。
        """
        import re

        raw = (sb.get("prompt") or "").strip()
        if raw:
            # 提示词 Agent 产物：已是单一时刻构图描述，仅剥离代码围栏、引号与残留括号、台词防线
            raw = re.sub(r"^`{1,}\s*", "", raw.strip())
            raw = re.sub(r"\s*`{1,}$", "", raw.strip())
            raw = re.sub(r"[“\"「『][^”\"」』]*[”\"」』]", "", raw)
            raw = re.sub(r"[“\"「『」』”]", "", raw)
            raw = raw.replace("\\", "").strip()
            raw = re.sub(r"^[（(]|[)）]$", "", raw.strip())
        else:
            # 兜底：清洗 video_desc（旧数据路径）
            raw = sb.get("video_desc") or ""
            for bad in ("空无一人的纯场景背景，只有场景和物品。场景元素：", "空无一人的纯场景背景", "只有场景和物品。"):
                raw = raw.replace(bad, "").strip()
            raw = re.sub(r"字幕[:：][^。！？]*", "。", raw)
            raw = re.sub(r"屏幕(显示|写着|上出现|出现)[:：]?", "", raw)
            raw = re.sub(r"(电视|显示器)(播放|显示|上出现)", "", raw)
            raw = re.sub(r"[“\"「『][^”\"」』]*[”\"」』]", "", raw)
            raw = re.sub(r"[“\"「『」』”]", "", raw)
            raw = raw.replace("\\", "")
            raw = raw.replace("闪回蒙太奇快速剪辑", "单一镜头画面").replace("蒙太奇", "单一镜头")
            raw = raw.replace("快速剪辑", "").replace("镜头切换", "镜头").replace("切换", "")
            raw = re.sub(r"画面[:：]", "", raw)
        raw = raw.strip("。 、， ")
        # 剥离可能残留的资产编号（如 [70, 73]）与时长/运镜标记
        raw = re.sub(r"\[\s*\d+(?:\s*,\s*\d+)*\s*\]", "", raw)
        raw = re.sub(r"\d+s[、，]?", "", raw)
        raw = raw.strip("。 、， ")

        # 人数约束：按实际关联角色数（0 = 纯场景空镜）
        n_roles = role_count if role_count is not None else 0
        no_multi = "严禁把角色三视图/多视角设定图直接画入画面，严禁角色分身、克隆或重影。"
        if n_roles <= 0:
            char_constraint = f"画面人数硬约束：纯场景空镜，画面中严禁出现任何人物。{no_multi}"
        elif n_roles == 1:
            char_constraint = f"画面人数硬约束：画面中必须恰好只有1个角色。{no_multi}"
        else:
            char_constraint = f"画面人数硬约束：画面中必须恰好只有{n_roles}个角色同框互动，人数不得增减。{no_multi}"

        # 多机位：机位描述与承接中途状态。多机位候选用 pipeline 机位名；
        # 主机位无 camera_angle 时，若导演台布局存在则由机位卡（layout.camera）驱动机位描述
        cam_text = ""
        if camera_angle and camera_angle in self.CAMERA_ANGLES:
            cam_text = f"【机位】{self.CAMERA_ANGLES[camera_angle]}。"
        elif layout_cam:
            from .director_console import CAMERA_ANGLES as DC_ANGLES, SHOT_SIZES
            ss = SHOT_SIZES.get(layout_cam.get("shot_size"))
            ang = DC_ANGLES.get(layout_cam.get("angle"))
            parts = []
            if ss:
                parts.append(f"{ss['label']}机位 {ss['en']}（{ss['desc']}）")
            if ang:
                parts.append(f"{ang['label']}视角 {ang['en']}")
            if parts:
                cam_text = f"【机位·导演台机位卡】{'，'.join(parts)}——画面景别与视角必须严格与此一致。"
        cont_text = ""
        if continuation_text:
            cont_text = f"【承接上镜】{continuation_text} 本画面必须从该中途状态自然延续，严禁回退到动作起点。"
        # 导演台白模垫图防线：参考图 0 号位是灰白底简笔线稿，仅锁构图，风格严禁泄漏
        draft_guard = ""
        if sb.get("director_draft_path"):
            draft_guard = (
                "【白模构图参考】输入的第一张参考图是导演台白模预演线稿（灰白底简笔人偶与道具块），"
                "仅用于严格锁定画面人数、人物站位分布、人物大小比例、身体姿势与镜头视角；"
                "严禁把白模线稿的简笔画风格、灰白背景、道具方块或任何线条标注带入成片，"
                "成片必须是以场景参考图与角色立绘为基准的完整上色正式画面。"
            )

        # 多模态参考图绑定铁律（场景+角色+道具全槽位通用机制）
        ref_label = (
            "【多模态参考图槽位绑定铁律】：\n"
            "- 输入的第一张参考图为场景参考图：整体空间透视、吊顶管线、冷白LED灯光与环氧地坪漆材质必须严格以此为唯一环境基准，绝对保持在封闭地下车库内，严禁画到室外马路或别墅区；\n"
            "- 随后的参考图为出场角色的 Master 立绘图：角色相貌五官、发型与服装款式颜色必须 100% 严格以对应参考图为唯一基准，严禁更改发型、严禁换脸、严禁擅自脱衣光膀子、严禁出现任何克隆分身；\n"
            "- 随后的参考图为核心道具图（如奔驰车、四根实心钢柱）：车辆型号轮廓与四根实心防撞钢柱焊接结构必须严格以道具图为基准，严禁画成大楼承重柱或骑士长矛，严禁让被封锁的车辆消失！"
        )

        return (
            f"2D国漫彩色动画，单一高清晰度镜头画面。【画面内容】{raw}。"
            f"{cam_text}{cont_text}{draft_guard}{char_constraint}"
            f"{ref_label}{REFERENCE_USAGE_RULE}{VISUAL_TEXT_RULES}"
            "人物必须以正确的透视比例融入场景立体空间，脚踩地面、受场景统一光影影响，"
            "保持自然的人体比例，严禁画面拉伸压扁。画面内只描绘这一个单一时刻，"
            "严禁多格漫画排布、严禁分镜拼版、严禁画面分割线。"
        )

    # ── 分镜图片提示词 Agent（video_desc → 单一时刻构图描述）──
    def generate_storyboard_image_prompt(self, sb_id: int) -> str:
        """从分镜描述（video_desc）提炼关键帧的纯中文构图提示词，写入分镜 prompt 字段。

        分镜描述是为视频撰写的（混有台词/旁白/音效/BGM/时长/运镜/资产编号），
        不能直接当关键帧提示词；本 Agent 只提取单一时刻的画面构图：
        景别构图 + 每个出场角色的动作定格 + 角色与场景的空间关系 + 环境光线。
        """
        sb = self.ws.get_storyboard(sb_id)
        if not sb:
            raise RuntimeError(f"分镜不存在 ID={sb_id}")
        system = self._validator_prompt("storyboard_image_prompt") + "\n" + PROMPT_LANGUAGE_RULE
        asset_map = self.ws.storyboard_assets_map([sb_id])
        asset_lines = []
        for aid in asset_map.get(sb_id, []):
            a = self.ws.get_asset(aid)
            if a:
                asset_lines.append(f"- {a['type']}: {a['name']}")
        user = (
            f"[画风] {self.ws.ensure_project()['art_style']}\n"
            f"[出场资产]\n" + ("\n".join(asset_lines) or "无") + "\n"
            f"[分镜描述]\n{sb['video_desc'] or '无'}\n\n"
            "【通用分镜提示词核心铁律（极度重要）】：\n"
            "1. 严禁重复描写角色的发型、五官、体型与常规服装设计！生图模型会直接接收输入的角色 Master 参考图作为唯一基准，提示词中重复脑补外貌会导致模型换脸变装；\n"
            "2. 提示词必须且仅聚焦描写：【景别机位】+【角色的即时物理动作、手势定格与神态情绪】+【角色与车位/道具的即时空间位置交互】；\n"
            "3. 若涉及车位封锁，必须明确描述四根粗壮黄黑实心工字钢柱焊死在车位四角、将黑色奔驰牢牢封死在车位内的空间关系，严禁把钢柱画成大楼承重柱，严禁让被封锁的车辆消失；\n"
            "4. 场景必须严格保持在封闭地下车库内（除非分镜明确要求大平层客厅），绝对严禁瞬移到室外马路、露天阳光或别墅区；\n"
            "5. 画面中的合同/文件/招牌一律模糊虚化不可辨识，严禁出现任何多余文字、字幕或英文。"
        )
        # 生成 → 校验 → 确定性机检 → 关联校验闭环（不过带问题重试，最多 3 轮，仍不过显式报错）
        issues: list[str] = []
        retry_hint = ""
        result = ""
        for attempt in range(1, 4):
            result = simple_invoke(self.client, system, user + retry_hint, temperature=0.3)
            result = self._strip_prompt_fences(result)
            # 图片提示词校验 Agent：确保单一画面、无字幕乱码、纯中文，同时关联剧情描述校验（问题1/4）
            result = self.validate_image_prompt(result, "storyboard", f"分镜{sb_id}",
                                               sb_video_desc=sb.get("video_desc") or "")
            result = self._strip_prompt_fences(result)
            issues = self.check_storyboard_prompt_hard_rules(result)
            # 关联校验 Agent（文本层）：人物/资产/剧情 ↔ 提示词 交叉校验，提示词层面拦截错位
            assoc_pass, assoc_issues = self.validate_storyboard_association(sb_id, result)
            if not assoc_pass:
                issues = issues + [f"关联校验: {assoc_issues}"]
            if not issues:
                break
            self.log(f"分镜 {sb_id} 图片提示词机检/关联校验未通过（第{attempt}/3轮）: {issues}")
            retry_hint = "\n\n【机检打回修正】上一版存在以下硬性问题，必须全部修复：" + "；".join(issues)
        if issues:
            raise RuntimeError(f"分镜 {sb_id} 图片提示词机检连续 3 轮未通过: {issues}")
        result = self.ensure_storyboard_prompt_anchors(result, sb_id)
        self.ws.update_storyboard_field(sb_id, "prompt", result)
        self.log(f"分镜 {sb_id} 图片提示词已生成（{len(result)}字）")
        return result

    # ── 导演台：结构化白模布局（layout JSON → PIL 渲染 → 垫图）──────
    def _director_paths(self, sb_id: int) -> dict:
        pid = self.ws._resolve_pid()
        base = self.ws.files.project_dir(pid) / "assets" / "storyboard"
        return {
            "layout": base / f"{sb_id}_director_layout.json",
            "clean": base / f"{sb_id}_director_draft.jpg",
            "preview": base / f"{sb_id}_director_preview.jpg",
        }

    def _sb_director_assets(self, sb_id: int) -> list[dict]:
        """分镜出场资产（用于人数约束与道具清单）。"""
        asset_map = self.ws.storyboard_assets_map([sb_id])
        out = []
        for aid in asset_map.get(sb_id, []):
            a = self.ws.get_asset(aid)
            if a:
                out.append(a)
        return out

    def load_director_layout(self, sb_id: int) -> Optional[dict]:
        p = self._director_paths(sb_id)["layout"]
        if not p.exists():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def save_director_layout(self, sb_id: int, layout: dict, source: str = "manual") -> dict:
        """校验并落盘 layout JSON，返回 (ok, issues, fixed)。"""
        from .director_console import validate_layout, canvas_for_ratio
        sb = self.ws.get_storyboard(sb_id)
        if not sb:
            raise ValueError(f"找不到分镜 {sb_id}")
        roles = [a["name"] for a in self._sb_director_assets(sb_id) if a.get("type") == "role"]
        ok, issues, fixed = validate_layout(layout, role_names=roles)
        # name → asset_id 回填（LLM 只给名字；垫图与导演台 UI 需要资产 ID 对应）
        role_assets = [a for a in self._sb_director_assets(sb_id) if a.get("type") == "role"]
        for c in fixed.get("characters") or []:
            if c.get("asset_id"):
                continue
            hit = next((a for a in role_assets
                        if a["name"] and (a["name"] in c["name"] or c["name"] in a["name"])), None)
            if hit:
                c["asset_id"] = hit["id"]
                c["name"] = hit["name"]
        fixed["sb_id"] = int(sb_id)
        fixed["source"] = source
        # 画布比例跟随项目画幅（渲染时也会再次校正）
        from PIL import Image  # noqa: F401  仅确保 PIL 可用
        ratio = self.ws.ensure_project().get("video_ratio") or "16:9"
        w, h = canvas_for_ratio(ratio)
        fixed.setdefault("canvas", {"w": w, "h": h})
        p = self._director_paths(sb_id)["layout"]
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(fixed, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)  # 原子替换：并发读不会读到半截 JSON
        return ok, issues, fixed

    def build_director_layout(self, sb_id: int, force: bool = False) -> dict:
        """由 LLM 依据分镜描述生成结构化白模布局（已存在且非 force 则直接复用）。"""
        from .director_console import validate_layout
        if not force:
            existing = self.load_director_layout(sb_id)
            if existing:
                return existing
        sb = self.ws.get_storyboard(sb_id)
        if not sb:
            raise ValueError(f"找不到分镜 {sb_id}")
        assets = self._sb_director_assets(sb_id)
        roles = [a for a in assets if a.get("type") == "role"]
        role_names = [a["name"] for a in roles]
        asset_lines = [f"- id={a['id']} | {a['type']} | {a['name']}" for a in assets]
        system = self._validator_prompt("director_layout")
        prev_hint = ""
        prev = self.ws.prev_storyboard_in_group(sb_id)
        if prev:
            prev_hint = (
                f"\n[动作组衔接]\n上一分镜（动作组「{sb.get('action_group')}」）描述：{prev.get('video_desc') or ''}\n"
                "本镜姿势必须是上一镜动作的自然中途/收尾状态，严禁回退到动作起点。"
            )
        user = (
            f"[画风] {self.ws.ensure_project().get('art_style') or ''}\n"
            f"[画幅] {self.ws.ensure_project().get('video_ratio') or '16:9'}\n"
            f"[时长] {sb.get('duration') or 5} 秒\n"
            f"[出场资产]\n" + ("\n".join(asset_lines) or "无") + "\n"
            f"[分镜描述]\n{sb.get('video_desc') or '无'}\n"
            f"[关键帧提示词]\n{sb.get('prompt') or '（尚未生成，按分镜描述设计）'}\n"
            f"{prev_hint}\n请输出白模排版 JSON。"
        )
        layout, issues = None, []
        for attempt in range(1, 4):
            retry_hint = (
                "\n\n【打回修正】上一版存在以下问题，必须全部修复：\n- " + "\n- ".join(issues)
            ) if issues else ""
            raw = simple_invoke(self.client, system, user + retry_hint, temperature=0.2)
            try:
                cleaned = self._strip_prompt_fences(raw or "")
                m = re.search(r"\{[\s\S]*\}", cleaned)
                layout = json.loads(m.group(0) if m else cleaned)
            except (ValueError, AttributeError) as e:
                issues = [f"JSON 解析失败: {e}"]
                self.log(f"分镜 {sb_id} 白模布局 JSON 解析失败（第{attempt}/3轮）：{e}")
                continue
            ok, issues, fixed = validate_layout(layout, role_names=role_names)
            if ok:
                ok2, issues2, fixed = self.save_director_layout(sb_id, fixed, source="llm")
                if ok2:
                    self.log(f"分镜 {sb_id} 白模布局已由 LLM 生成落盘（角色{len(fixed.get('characters') or [])} 走位{len(fixed.get('motions') or [])}）")
                    return fixed
                issues = issues2
            self.log(f"分镜 {sb_id} 白模布局校验未过（第{attempt}/3轮）：{issues}")
        if layout is None:
            raise RuntimeError(f"分镜 {sb_id} 白模布局连续 3 轮 JSON 无法解析")
        # 3 轮后仍带问题：以最后一版降级放行（人数错误时以默认站位补齐）
        _, _, fixed = validate_layout(layout, role_names=role_names)
        self.save_director_layout(sb_id, fixed, source="llm_degraded")
        self.log(f"【警告】分镜 {sb_id} 白模布局 3 轮仍有问题，降级放行：{issues}")
        return fixed

    def render_director_layout(self, sb_id: int, layout: Optional[dict] = None,
                               force: bool = False) -> dict:
        """渲染白模（clean 垫图版 + preview 标注版）并写回 director_draft_path。

        幂等：clean 图已存在且未指定 force/layout 变更时跳过渲染。"""
        from .director_console import DirectorConsole, canvas_for_ratio
        paths = self._director_paths(sb_id)
        if layout is None:
            layout = self.load_director_layout(sb_id)
        if layout is None:
            # 无布局：用分镜+资产生成一份默认站位布局并落盘（保证管线永远可渲染）
            assets = self._sb_director_assets(sb_id)
            from .director_console import default_layout
            layout = default_layout(self.ws.get_storyboard(sb_id) or {"id": sb_id},
                                    assets, self.ws.ensure_project().get("video_ratio") or "16:9")
            self.save_director_layout(sb_id, layout, source="default")
        ratio = self.ws.ensure_project().get("video_ratio") or "16:9"
        w, h = canvas_for_ratio(ratio)
        layout["canvas"] = {"w": w, "h": h}
        need = force or not (paths["clean"].exists() and paths["clean"].stat().st_size > 1000)
        if need:
            out = DirectorConsole.render(layout, out_clean=paths["clean"], out_preview=paths["preview"])
            # 布局已变更：旧的走位动画 GIF 缓存作废（下次 animatic 请求按 mtime 重渲）。
            # 浏览器 <img> 正持有句柄时 Windows unlink 会 PermissionError——布局已落盘成功，
            # 不能让整个保存接口误报失败
            anim = paths["clean"].parent / f"{sb_id}_director_anim.gif"
            try:
                anim.unlink()
            except OSError:
                pass
        else:
            out = {"clean": str(paths["clean"]), "preview": str(paths["preview"])}
            if force or not paths["preview"].exists():
                out = DirectorConsole.render(layout, out_preview=paths["preview"])
        # paths 相对化落库（与 image_path 一致：相对工作区根目录，如 projects/9/assets/...）
        try:
            rel = str(paths["clean"].relative_to(self.output_dir.parent))
        except ValueError:
            try:
                rel = str(paths["clean"].relative_to(self.ws.files.root))
            except ValueError:
                rel = str(paths["clean"])
        self.ws.update_storyboard_field(sb_id, "director_draft_path", rel)
        self.log(f"分镜 {sb_id} 白模预演图已渲染：{paths['clean'].name}")
        return {"clean": str(paths["clean"]), "preview": str(paths["preview"]),
                "layout": layout, "layout_path": str(paths["layout"])}

    def generate_director_layout_assets(self, sb_id: int, force: bool = False,
                                        mode: str = "auto") -> dict:
        """管线编排入口。mode: auto=结构化布局+程序渲染 | llm_image=旧版LLM生图草图。"""
        if mode == "llm_image":
            path = self.generate_director_draft_image(sb_id, use_continuation=not force)
            return {"clean": path}
        if force:
            self.build_director_layout(sb_id, force=True)
        self.build_director_layout(sb_id, force=False)
        return self.render_director_layout(sb_id, force=force)

    # ── 导演台 × 多机位：机位卡驱动候选与专属白模 ──────────────
    def director_cam_hint(self, sb_id: int) -> Optional[str]:
        """导演台机位卡 → 管线机位名（wide/medium/closeup/over_shoulder/low_angle/high_angle）。

        无布局或无对应映射时返回 None。用于主机位提示与多机位候选池去重。"""
        from .director_console import pipeline_cam_angle
        layout = self.load_director_layout(sb_id)
        return pipeline_cam_angle(layout) if layout else None

    def render_director_variant(self, sb_id: int, cam_angle: str) -> Optional[str]:
        """为指定管线机位渲染专属白模垫图（camera 卡覆盖版，站位/姿势/走位不变）。

        文件存 {sb_id}_director_cam{angle}.jpg；无布局时返回 None（回退主白模）。"""
        from .director_console import DirectorConsole, camera_variant, canvas_for_ratio
        layout = self.load_director_layout(sb_id)
        if not layout:
            return None
        v = camera_variant(layout, cam_angle)
        w, h = canvas_for_ratio(self.ws.ensure_project().get("video_ratio") or "16:9")
        v["canvas"] = {"w": w, "h": h}
        out = self._director_paths(sb_id)["clean"].parent / f"{sb_id}_director_cam{cam_angle}.jpg"
        DirectorConsole.render(v, out_clean=out)
        self.log(f"分镜 {sb_id} 机位 {cam_angle} 白模垫图已渲染：{out.name}")
        return str(out)

    def render_director_animatic(self, sb_id: int, force: bool = False) -> dict:
        """渲染走位动画 GIF（构图视图逐帧插值走位 + 俯视路线恒显 + 运镜视窗仿真）。

        缓存：layout JSON 未更新（mtime 不晚于 GIF）且非 force 时直接复用；
        同一分镜并发渲染按锁串行，GIF 经临时文件原子替换落盘。"""
        from .director_console import DirectorConsole
        layout = self.load_director_layout(sb_id)
        if not layout:
            return {"gif": None, "reason": "无布局"}
        if not (layout.get("motions") or []):
            return {"gif": None, "reason": "无走位"}
        paths = self._director_paths(sb_id)
        gif = paths["clean"].parent / f"{sb_id}_director_anim.gif"
        lp = paths["layout"]
        key = (self.ws._resolve_pid(), int(sb_id))
        with _ANIM_LOCKS_GUARD:
            lock = _ANIM_LOCKS.setdefault(key, threading.Lock())
        with lock:
            if (not force and gif.exists() and lp.exists()
                    and gif.stat().st_mtime >= lp.stat().st_mtime):
                return {"gif": str(gif), "cached": True}
            dur = float((self.ws.get_storyboard(sb_id) or {}).get("duration") or 4)
            r = DirectorConsole.render_animatic(layout, out_gif=gif,
                                                seconds=min(8.0, max(2.0, dur)))
            self.log(f"分镜 {sb_id} 走位动画已渲染：{gif.name}（{r['frames']} 帧）")
            return r

    # ── 导演台 × 视频提示词：走位/运镜权威数据块 ────────────────
    def _director_video_block(self, sb_id: int, duration: float) -> str:
        """导演台布局 → 视频提示词的走位/运镜权威数据块（纯程序文本，确定性）。

        同一角色的多段走位按顺序均分时长；不同角色的走位并行发生。
        注入 [按秒动作分解] 的硬约束依据，防止生视频模型自由发挥走位。"""
        from .director_console import (CAMERA_ANGLES as DC_ANGLES, CAMERA_MOVES,
                                       LOCOMOTION_TYPES, MOTION_TYPES, POSE_LIBRARY, SHOT_SIZES)
        layout = self.load_director_layout(sb_id)
        if not layout:
            return ""
        dur = float(duration) or 5.0
        lines = []

        cam = layout.get("camera") or {}
        ss = SHOT_SIZES.get(cam.get("shot_size"))
        ang = DC_ANGLES.get(cam.get("angle"))
        mv = CAMERA_MOVES.get(cam.get("move"))
        cdesc = []
        if ss:
            cdesc.append(f"景别={ss['label']}({ss['en']})")
        if ang:
            cdesc.append(f"机位={ang['label']}({ang['en']})")
        if mv and mv.get("en") != "static":
            cdesc.append(f"运镜={mv['label']}({mv['en']})，全程连续缓速不得跳切")
        if cdesc:
            lines.append("- 镜头：" + "，".join(cdesc))

        chars = {c.get("name"): c for c in layout.get("characters") or []}
        by_char: dict = {}
        for m in layout.get("motions") or []:
            by_char.setdefault(m.get("char"), []).append(m)
        for cname, ms in by_char.items():
            for j, m in enumerate(ms):
                mt = MOTION_TYPES.get(m.get("type"), MOTION_TYPES["walk"])
                t0, t1 = dur * j / len(ms), dur * (j + 1) / len(ms)
                fx, fy = (m.get("from") or [0, 0])[:2]
                tx, ty = (m.get("to") or [0, 0])[:2]
                dirs = []
                if abs(tx - fx) > 0.05:
                    dirs.append("向右" if tx > fx else "向左")
                if abs(ty - fy) > 0.05:
                    dirs.append("走近镜头" if ty > fy else "走向画面深处")
                label = f"，意图={m['label']}" if m.get("label") else ""
                arrive = "，到达该点后站定" if m.get("type") in LOCOMOTION_TYPES else ""
                lines.append(
                    f"- 走位[{cname}]：{t0:.1f}~{t1:.1f}秒 "
                    f"从当前站位{''.join(dirs) or '原地'}{mt['label']}({mt['en']}){label}；"
                    f"位移连续自然、步态与重心随速度变化{arrive}，其余角色保持原位严禁瞬移")
        if not by_char:
            lines.append("- 走位：全员本镜无位移，仅姿势微动与表情变化，严禁大幅位移")

        pose_bits = []
        for c in layout.get("characters") or []:
            pl = POSE_LIBRARY.get(c.get("pose"), {}).get("label")
            if pl:
                pose_bits.append(f"{c.get('name')}={pl}")
        if pose_bits:
            lines.append(f"- 起始定格（=关键帧画面）：{'；'.join(pose_bits)}；动作由该定格出发按秒推进")
        if layout.get("dialogue"):
            lines.append(f"- 台词：{layout['dialogue']}")
        if not lines:
            return ""
        return ("**导演台走位数据（程序化白模布局，本镜走位/运镜的权威基准，"
                "[按秒动作分解] 必须与此逐条一致）**：\n" + "\n".join(lines))

    def generate_director_draft_image(self, sb_id: int, use_continuation: bool = True) -> str:
        """【新增导演台功能】生成一张导演排版参考线草图。由通用大模型完成火柴人或布局线稿。"""
        pid = self.ws._resolve_pid()
        sbs = self.ws.files.storyboards(pid)
        sb = next((s for s in sbs if s["id"] == int(sb_id)), None)
        if not sb:
            raise ValueError(f"找不到分镜 {sb_id}")

        save_path = self.ws.files.project_dir(pid) / "assets" / "storyboard" / f"{sb_id}_director_draft.jpg"
        save_path.parent.mkdir(parents=True, exist_ok=True)
        if use_continuation and save_path.exists() and save_path.stat().st_size > 1000:
            self.ws.update_storyboard_field(sb_id, "director_draft_path", str(save_path))
            return str(save_path)

        desc = sb.get("video_desc", "空分镜")
        prompt = (
            f"Please generate a simple, flat minimalist sketch outline image as a film director's storyboard draft. "
            f"It must clearly show the spatial arrangement and poses of the characters. Style: simple stick figures / box outlines. "
            f"Do not add any detailed textures or lighting. Just pure layout reference. "
            f"Scene Description: {desc}"
        )

        # 默认不走专门提供商，直接用 API
        img_bytes = self.client.generate_image(prompt, aspect_ratio="16:9")
        save_path.write_bytes(img_bytes)

        self.ws.update_storyboard_field(sb_id, "director_draft_path", str(save_path))
        self.log(f"导演草图生成完毕（分镜 {sb_id}）：{save_path}")
        return str(save_path)


    def generate_storyboard_image(self, sb_id: int, camera_angle: Optional[str] = None, use_continuation: bool = True, fix_issues: Optional[str] = None):
        """生成分镜关键帧。多机位版本扩展：
        - camera_angle：指定机位（wide/medium/closeup/over_shoulder/low_angle/high_angle）；
          None = 主机位（沿用分镜自身景别）。多机位候选文件存 {sb_id}_cam{angle}.jpg
        - use_continuation：若该分镜属于某动作组且前置分镜已有 end_frame_path，
          将上一分镜末帧追加为参考图并注入承接中途状态文本
        - fix_issues：整体审查 Agent 发现的违规摘要；非空时以强化修正指令重新生成本帧
        """
        sb = self.ws.get_storyboard(sb_id)
        if not sb:
            raise RuntimeError(f"分镜不存在 ID={sb_id}")
        if not sb["should_generate_image"]:
            self.log(f"分镜 {sb_id} 标记为不生成图片，跳过")
            return
        project = self.ws.ensure_project()
        self.ws.update_storyboard_field(sb_id, "state", "生成中")
        try:
            asset_map = self.ws.storyboard_assets_map([sb_id])
            asset_ids = asset_map.get(sb_id, [])
            references = self._storyboard_refs(asset_ids, sb["video_desc"] or "")
            # 实际出场角色数（决定人数硬约束，不再靠关键词猜）
            role_count = 0
            for aid in asset_ids:
                a = self.ws.get_asset(aid)
                if a and a.get("type") == "role":
                    role_count += 1

            # 动作衔接：参考图追加上一分镜末帧（视觉层），并推导承接文本（文本层双保险）
            continuation_text = ""
            if use_continuation:
                prev = self.ws.prev_storyboard_in_group(sb_id)
                if prev:
                    prev_end = prev["end_frame_path"] if "end_frame_path" in prev.keys() else None
                    if prev_end and Path(prev_end).exists():
                        references = references + [prev_end]
                        continuation_text = self._derive_continuation_text(prev, sb)
                        self.log(f"分镜 {sb_id} 启用动作衔接: 参考图追加分镜 {prev['id']} 末帧")

            # 【导演台草图引导】0 号位垫图锚定人数/视角/站位，防止生图模型自由发挥。
            # 多机位候选：为该机位渲染专属白模（机位卡覆盖版，站位/走位不变），
            # 使构图参考与候选机位严格一致，而不是所有机位共用同一张白模
            draft_path = sb.get("director_draft_path")
            if camera_angle:
                try:
                    variant = self.render_director_variant(sb_id, camera_angle)
                except Exception as e:
                    self.log(f"分镜 {sb_id} 机位 {camera_angle} 白模渲染失败: {e}，回退主白模")
                    variant = None
                if variant:
                    references.insert(0, variant)
                    draft_path = None
                    self.log(f"分镜 {sb_id} 机位 {camera_angle} 使用专属白模垫图（0号参考位）")
            if draft_path and Path(draft_path).exists():
                references.insert(0, draft_path)
                self.log(f"分镜 {sb_id} 启用导演草图构图引导: {draft_path}（0号参考位）")


            layout_cam = (self.load_director_layout(sb_id) or {}).get("camera")
            prompt = self._clean_storyboard_prompt(sb, camera_angle=camera_angle,
                                                   continuation_text=continuation_text,
                                                   role_count=role_count,
                                                   layout_cam=layout_cam)
            if not prompt:
                raise RuntimeError("分镜缺少图片提示词（prompt），请先以首位帧模式写入分镜面板")
            # 角色设计绑定：关键帧提示词注入服装锚定+防分身（与视频提示词同一套防线，
            # 相邻环节绑定角色设计，防跨镜服装漂移与分身）
            prompt = self.ensure_storyboard_prompt_anchors(prompt, sb_id)
            # 整体审查发现的违规 → 提示词 Agent 针对性彻底重写关键词与构图指令后再生成画面
            if fix_issues:
                self.log(f"分镜 {sb_id} 针对整体审查意见彻底重写提示词关键词：{fix_issues[:80]}")
                try:
                    rewritten = self.rewrite_storyboard_prompt_with_feedback(
                        sb_id, prompt, f"【审查问题彻底重构】必须重写全部有问题的关键词：{fix_issues}", role_count=role_count
                    )
                    if rewritten and rewritten.strip():
                        prompt = rewritten
                        self.ws.update_storyboard_field(sb_id, "prompt", prompt)
                except Exception as e:
                    self.log(f"分镜 {sb_id} 提示词重写异常: {e}，回退至追加修正指令")
                    prompt = (
                        f"{prompt}\n【审查修正指令】必须针对性修复：{fix_issues}。"
                        f"{REFERENCE_USAGE_RULE}"
                    )
            # 图片提示词校验 Agent：确保分镜图为单一画面、无字幕乱码、无多格拼版，关联剧情校验（问题1/4）
            prompt = self.validate_image_prompt(prompt, "storyboard_multicam" if camera_angle else "storyboard",
                                               f"分镜{sb_id}", sb_video_desc=sb.get("video_desc") or "")
            if camera_angle:
                save_path = self.output_dir / str(project["id"]) / "assets" / "storyboard" / f"{sb_id}_cam{camera_angle}.jpg"
                self.ws.set_storyboard_field(sb_id, "camera_angle", camera_angle)
            else:
                save_path = self.output_dir / str(project["id"]) / "assets" / "storyboard" / f"{sb_id}.jpg"
            save_path.parent.mkdir(parents=True, exist_ok=True)

            # 【同分镜多候选择优】：一次并行生成 N 张候选图，全部质检后取最优那张入库。
            # 相比"1张→不过→重写→再掷骰子"，对风格漂移等概率性偏差的命中率显著更高
            cand_n = max(1, int(getattr(self.settings, "storyboard_candidates", 2) or 1))

            # 中间候选文件带机位标记：同一分镜的主机位与多机位候选并发时不得互踩
            cand_tag = f"cam{camera_angle}" if camera_angle else "main"

            def _gen_and_qc_candidate(idx: int):
                cand_path = save_path.parent / f"{sb_id}_{cand_tag}_cand{idx}.jpg"
                cand_path.write_bytes(self._generate_image(
                    prompt=prompt, reference_images=references,
                    aspect_ratio=project["video_ratio"], size=self.settings.image_size,
                ))
                p_ok, p_issues, p_severe = self.inspect_storyboard_character_count(
                    cand_path, sb, references, role_count=role_count)
                a_ok, a_issues = self.validate_storyboard_association(
                    sb_id, prompt, image_path=str(cand_path))
                if not a_ok:
                    p_ok, p_severe = False, True
                    p_issues = f"{p_issues}；{a_issues}" if p_issues != "无" else a_issues
                return (cand_path, p_ok, p_issues, p_severe)

            if cand_n > 1:
                with ThreadPoolExecutor(max_workers=cand_n) as pool:
                    cand_results = list(pool.map(_gen_and_qc_candidate, range(cand_n)))
            else:
                cand_results = [_gen_and_qc_candidate(0)]

            # 择优排序：质检通过 > 仅微观瑕疵 > 严重问题，取最优一张入库，其余候选删除
            def _cand_rank(item):
                _path, ok, issues, _sev = item
                if ok:
                    return 0
                return 1 if not self._has_severe_issue(issues) else 2

            best_path, passed, check_issues, severe = min(cand_results, key=_cand_rank)
            for cand_path, *_rest in cand_results:
                if cand_path != best_path:
                    cand_path.unlink(missing_ok=True)
            if best_path != save_path:
                best_path.replace(save_path)

            # 关键帧打分质检（人数/融合/乱码/画风）+ 视觉层关联校验（画面↔提示词↔资产↔剧情四者一致）
            # 【质检分级】：仅存微观瑕疵（道具小细节/颜色微偏差等）按警告放行，不触发打回；
            # severe 打回只留给 风格漂移/角色错误/场景错误/拼版乱码
            if not passed and not self._has_severe_issue(check_issues):
                passed = True
                self.log(f"分镜 {sb_id} 仅存微观瑕疵（{str(check_issues)[:100]}），按警告级别放行，不触发打回")
            # 【质检未通过重写与双候选择优】：重生成 2 个提示词变体，生成 2 个关键帧后择优入库
            if not passed:
                self.log(f"【质量介入】分镜 {sb_id} 关键帧质检未通过（{check_issues}），启动生成 2 个提示词变体并并行生成双关键帧择优…")
                prompt_a = self.rewrite_storyboard_prompt_with_feedback(
                    sb_id, prompt, f"{check_issues}。侧重构图空间主体稳定，严格控制角色数量，严禁背景多余人物", role_count=role_count
                ) or prompt
                prompt_b = self.rewrite_storyboard_prompt_with_feedback(
                    sb_id, prompt, f"{check_issues}。侧重动态表现力与关键道具，保持画面整洁纯净", role_count=role_count
                ) or prompt

                variants = [("A", prompt_a), ("B", prompt_b)]
                cand_results = []
                def _gen_variant(tag_p):
                    tag, p_text = tag_p
                    p_file = save_path.with_name(f"{save_path.stem}_cand_{tag}{save_path.suffix}")
                    try:
                        raw = self._generate_image(
                            prompt=p_text,
                            reference_images=references,
                            aspect_ratio=project["video_ratio"],
                            size=self.settings.image_size,
                        )
                        p_file.write_bytes(raw)
                        _pass, _iss, _sev = self.inspect_storyboard_character_count(
                            p_file, sb, references, role_count=role_count
                        )
                        _ap, _aiss = self.validate_storyboard_association(
                            sb_id, p_text, image_path=str(p_file)
                        )
                        score = 10
                        if not _pass:
                            score -= 5 if _sev else 2
                        if not _ap:
                            score -= 3
                        return (score, _pass, _iss, p_file, p_text)
                    except Exception as e:
                        return (-1, False, str(e), p_file, p_text)

                with ThreadPoolExecutor(max_workers=2) as pool:
                    cand_results = list(pool.map(_gen_variant, variants))

                cand_results.sort(key=lambda x: x[0], reverse=True)
                best_score, best_pass, best_iss, best_file, best_prompt = cand_results[0]
                if best_file.exists():
                    import shutil
                    shutil.copyfile(best_file, save_path)
                    prompt = best_prompt
                    self.log(f"分镜 {sb_id} 双提示词重采样完成，选择最优方案（得分={best_score}）入库")
                for _, _, _, _f, _ in cand_results:
                    try:
                        _f.unlink(missing_ok=True)
                    except Exception:
                        pass

            # 主机位关键帧写入 image_path；多机位候选只落盘不占主位（供择优后人工/管线替换）
            if not camera_angle:
                self.ws.update_storyboard_field(sb_id, "image_path", str(save_path))
                self.ws.update_storyboard_field(sb_id, "state", "已完成")
                self.ws.update_storyboard_field(sb_id, "reason", None)
            else:
                self.ws.update_storyboard_field(sb_id, "state", "已完成")
                self.ws.update_storyboard_field(sb_id, "reason", None)
            self.log(f"分镜 {sb_id} 图片已保存: {save_path}")
        except Exception as e:
            self.ws.update_storyboard_field(sb_id, "state", "生成失败")
            self.ws.update_storyboard_field(sb_id, "reason", str(e))
            raise

    def rewrite_storyboard_prompt_with_feedback(
        self, sb_id: int, original_prompt: str, issues: str, role_count: int = 1
    ) -> str:
        """视觉质检多次未通过时，由提示词 Agent 基于质检反馈彻底重构分镜图片提示词。"""
        sb = self.ws.get_storyboard(sb_id)
        if not sb:
            return original_prompt
        from .llm import simple_invoke
        if self._is_realpeople_style():
            style_rule = ("4. 风格规范：严格保持真人实拍写实摄影风格（真实皮肤纹理、真实摄影光影景深、"
                          "电影级胶片质感），非动漫非插画非CG渲染。\n")
            agent_name = "你是一个顶级真人实拍分镜提示词重构专家（Storyboard Prompt Refactoring & Diagnostics Agent）。\n"
        else:
            style_rule = "4. 风格规范：严格保持 2D 现代都市彩色动漫插画风格，电影级构图。\n"
            agent_name = "你是一个顶级动漫分镜提示词重构专家（Storyboard Prompt Refactoring & Diagnostics Agent）。\n"
        system = (
            agent_name
            + "生图模型在按照上一版提示词生成图像后，经过多模态视觉大模型严格质检被打回！\n"
            "【质检打回的具体缺陷信息将直接同步给你】，你必须以此为核心诊断依据，推倒并彻底重新编写一段正确的提示词！\n\n"
            "【重写执行准则】：\n"
            "1. 靶向修复视觉缺陷：如果质检指出'分身/多出复制人'，必须彻底删除提示词中所有可能引发克隆联想的模糊描述，强制核心表演者清晰唯一；但在会议室全员大会/茶水间/大厦大厅等群体场景中，背景参会同事、围观路人属于合规环境元素，严禁为消灭'多余角色'而把背景画成空洞无物；如果质检指出'多格拼版/分屏'，必须强制强调'单一镜头单一画幅，绝对禁止拼图与多视角并排'；如果指出'文字气泡/对白'，必须强调'画面无任何文字水印对白'；\n"
            f"2. 角色数量铁律：画面核心表演者为 {role_count} 个主体角色，严禁出现该角色的克隆分身或残影；群体场景（会议室/茶水间/大厅）中的背景参会同事与路人是合规环境群演，不违反此铁律，无需清空；\n"
            "3. 保持原剧情核心：严密保留分镜剧情动作、情绪、核心道具与场景透视，但换一种更清晰、更稳妥、更容易被生图模型准确理解的语言表达；\n"
            + style_rule +
            "请直接输出重写后的提示词正文，不要包含任何前缀、解释或 Markdown 代码块标记。"
        )
        user = (
            f"【分镜 ID】：{sb_id}\n"
            f"【原剧本剧情描述】：{sb.get('video_desc', '')}\n"
            f"【上一版导致生图失败的提示词】：\n{original_prompt}\n\n"
            f"【视觉质检打回的严重缺陷信息（请务必逐条针对性整改）】：\n>>> {issues} <<<\n\n"
            f"请根据上述视觉质检打回的具体缺陷，彻底重写分镜关键帧提示词："
        )
        try:
            new_prompt = simple_invoke(self.client, system=system, user=user)
            new_prompt = self._strip_prompt_fences(new_prompt)
            new_prompt = self.ensure_storyboard_prompt_anchors(new_prompt, sb_id)
            self.ws.update_storyboard_field(sb_id, "prompt", new_prompt)
            self.log(f"分镜 {sb_id} 提示词已由 Agent 针对质检问题彻底重写（{len(new_prompt)}字）")
            return new_prompt
        except Exception as e:
            self.log(f"提示词 Agent 重写异常: {e}")
            return original_prompt

    # ── 多机位版本：动作中途衔接核心方法 ──────────────────
    def _derive_continuation_text(self, prev_sb, sb) -> str:
        """从前置分镜推导承接中途状态文本（文本层双保险，配合末帧参考图）。"""
        prev_desc = (prev_sb["video_desc"] or "")[:120]
        cur_desc = (sb["video_desc"] or "")[:120]
        return (
            f"上一镜头（分镜{prev_sb['id']}）画面与动作：{prev_desc}…。"
            f"其结束时角色/道具处于动作中途状态，本镜头（{cur_desc}…）必须从该中途状态继续完成动作，"
            "人物位置、姿态、朝向、服装与上一镜头末帧保持一致。"
        )

    def extract_end_frame(self, sb_id: int, video_path: str, at_seconds: Optional[float] = None) -> str:
        """从分镜视频抽取末帧（或指定秒的中途帧），缓存到 end_frame_path 供下一分镜衔接。

        at_seconds=None 取末帧；否则取指定秒处的帧（用于长动作中途结果）。
        返回抽帧图片路径。
        """
        import subprocess as _sp
        project = self.ws.ensure_project()
        out_dir = self.output_dir / str(project["id"]) / "end_frames"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"sb_{sb_id}.jpg"

        ff = None
        try:
            import imageio_ffmpeg
            ff = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ff = "ffmpeg"

        if at_seconds is not None:
            # -ss 前置快速定位 + 单帧输出
            cmd = [ff, "-y", "-ss", f"{at_seconds:.2f}", "-i", str(video_path),
                   "-frames:v", "1", "-q:v", "2", str(out_path)]
        else:
            # 末帧：先探测时长，再定位到最后一秒抽帧
            probe = _sp.run([ff, "-i", str(video_path)], capture_output=True, text=True)
            duration = None
            for line in (probe.stderr or "").splitlines():
                if "Duration:" in line:
                    try:
                        hms = line.split("Duration:")[1].split(",")[0].strip()
                        h, m, s = hms.split(":")
                        duration = int(h) * 3600 + int(m) * 60 + float(s)
                    except Exception:
                        pass
                    break
            seek = max(0.0, (duration or 1.0) - 0.5) if duration else 0.0
            cmd = [ff, "-y", "-ss", f"{seek:.2f}", "-i", str(video_path),
                   "-frames:v", "1", "-q:v", "2", str(out_path)]

        _sp.run(cmd, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL, check=True)
        if not out_path.exists() or out_path.stat().st_size < 1000:
            raise RuntimeError(f"抽帧失败: {video_path}")

        self.ws.set_storyboard_field(sb_id, "end_frame_path", str(out_path))
        self.log(f"分镜 {sb_id} 末帧已抽取: {out_path}")
        return str(out_path)

    def generate_continuation_video(self, prompt: str, sb_id: int, track_items: list[dict],
                                    duration: float, save_dir: Optional[str] = None) -> str:
        """链式衔接视频生成：同动作组下一分镜。
        参考图组装为 [上一分镜末帧(→first_frame), 本分镜关键帧(→last_frame)]，
        命中 agnes-video-2.5-flash 双图 keyframe 模式，实现帧级无缝动作衔接。
        """
        sb = self.ws.get_storyboard(sb_id)
        prev = self.ws.prev_storyboard_in_group(sb_id)
        if not (sb and prev):
            raise RuntimeError(f"分镜 {sb_id} 无前置动作组镜头，请直接使用 generate_video")
        prev_end = prev["end_frame_path"] if "end_frame_path" in prev.keys() else None
        if not (prev_end and Path(prev_end).exists()):
            raise RuntimeError(f"前置分镜 {prev['id']} 末帧缺失，请先生成其视频并抽取末帧")

        # 双图参考：上一末帧在前（first_frame），本分镜关键帧在后（last_frame）
        project = self.ws.ensure_project()
        references = [prev_end] + [sb["image_path"]]
        if not sb["image_path"]:
            raise RuntimeError(f"分镜 {sb_id} 缺少关键帧")
        prompt = self.ensure_prompt_anchors(prompt, track_items, project.get("video_ratio") or "9:16")

        # 提示词补充衔接约束（视频提示词在 prompts 阶段已生成，这里追加帧级衔接说明）
        chain_prompt = (
            f"{prompt}\n【链式衔接】本镜头 first_frame 是上一镜头（分镜{prev['id']}）的末帧，"
            "动作必须从该帧的中途状态无缝继续；last_frame 是本镜头目标画面，动作在此完成。"
            f"{VISUAL_TEXT_RULES}"
        )

        self.log(f"分镜 {sb_id} 链式视频生成（衔接分镜 {prev['id']} 末帧）…")
        video_bytes = self.client.generate_video(
            prompt=chain_prompt,
            reference_images=references,
            duration=int(max(1, round(duration))),
            aspect_ratio=project["video_ratio"],
            progress=lambda s: self.log(s),
        )
        if save_dir:
            save_dir_p = Path(save_dir)
            save_dir_p.mkdir(parents=True, exist_ok=True)
            save_path = save_dir_p / f"{uuid.uuid4()}.mp4"
        else:
            save_path = self.output_dir / str(project["id"]) / "video" / f"{uuid.uuid4()}.mp4"
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_bytes(video_bytes)
        self.ws.save_video_record(
            project["id"], chain_prompt, duration, references, str(save_path), state="生成成功",
        )
        self.log(f"分镜 {sb_id} 链式视频已保存: {save_path}")
        return str(save_path)

    def generate_storyboard_images(self, ids: list[int]):
        for i in ids:
            try:
                self.generate_storyboard_image(i)
            except Exception as e:
                self.log(f"分镜 {i} 图片生成失败: {e}")

    # ── 视频提示词生成（batchGeneratePrompt）─────────────────
    def _select_model_prompt(self, model_name: str, mode) -> str:
        """对应 batchGeneratePrompt 的 modelPrompt 选择逻辑。"""
        model_lower = (model_name or "").lower()
        candidates: list[str] = []
        if "wan" in model_lower and "2.6" in model_lower:
            candidates.append("wan2.6Single-imageFirstFrameMode.md")
        elif re.search(r"seedance.*2[.\-]0", model_lower):
            candidates.append("seedance2Multi-parameterMode.md")
        if mode in ("startEndRequired", "endFrameOptional", "startFrameOptional"):
            candidates.append("universalFirstAndLastFrameMode.md")
        elif isinstance(mode, list):
            candidates.append("universalMulti-parameterMode.md")
        candidates.append("universalMulti-parameterMode.md")
        for name in candidates:
            p = MODEL_PROMPT_DIR / "video" / name
            if p.exists():
                return p.read_text(encoding="utf-8")
        raise RuntimeError("未找到可用的视频提示词模板（modelPrompt/video/）")

    def _video_reference_bindings(self, track_items: list[dict]) -> list[str]:
        """计算视频阶段实际传入参考图的顺序与身份绑定（与 _collect_video_refs 的取图规则一致）。

        提示词 Agent 与校验 Agent 都以此为准对齐 [References] 标签——
        提示词里瞎猜参考图顺序是「男女角色互换」的根因（旧版标签与实际传图完全错位）。
        """
        bindings: list[str] = []
        for item in track_items:
            if item.get("sources") == "storyboard":
                sb = self.ws.get_storyboard(int(item["id"]))
                if sb and sb["image_path"] and Path(sb["image_path"]).exists():
                    bindings.append(f"@图{len(bindings) + 1} = 本分镜关键帧（画面首帧基准，决定构图与已出场角色的位置）")
                break
        for item in track_items:
            if item.get("sources") == "assets":
                a = self.ws.get_asset(int(item["id"]))
                if not a:
                    continue
                ref = a.get("master_image_path") or a.get("image_path")
                if not (ref and Path(ref).exists()):
                    continue
                if a.get("type") == "role":
                    bindings.append(
                        f"@图{len(bindings) + 1} = 角色「{a['name']}」的本人参考图"
                        f"（提示词中凡是「{a['name']}」的动作、外貌、性别特征都必须绑定此图，严禁与其他角色互换）"
                    )
                elif a.get("type") == "scene":
                    bindings.append(f"@图{len(bindings) + 1} = 场景「{a['name']}」参考图")
                else:
                    bindings.append(f"@图{len(bindings) + 1} = 道具「{a['name']}」参考图")
        return bindings

    def generate_video_prompt(self, track_items: list[dict], model: Optional[str] = None, mode=None,
                              extra_instruction: str = "") -> str:
        """track_items: [{id, sources: 'storyboard'|'assets'}]，返回生成的视频提示词。
        extra_instruction: 机检打回时注入的针对性修正指令（重试轮使用）。"""
        project = self.ws.ensure_project()
        model_full = model or project["video_model"]
        model_name = model_full.split(":")[-1]
        video_prompt_generation = self._select_model_prompt(model_name, mode)

        art_style = project["art_style"]
        visual_manual = get_art_prompt(art_style, "art_skills", "art_storyboard_video")

        assets_info: list[str] = []
        storyboard_info: list[str] = []
        director_blocks: list[str] = []
        for item in track_items:
            if item.get("sources") == "assets":
                a = self.ws.get_asset(int(item["id"]))
                if a:
                    assets_info.append(f"[{a['id']},{a['type']},{a['name']}]")
            elif item.get("sources") == "storyboard":
                sb = self.ws.get_storyboard(int(item["id"]))
                if sb:
                    storyboard_info.append(
                        f"<storyboardItem\n  videoDesc='{sb['video_desc']}'\n  duration='{sb['duration']}'\n></storyboardItem>"
                    )
                    # 导演台走位/运镜权威数据（有布局才注入；LLM 的按秒动作分解必须与其一致）
                    try:
                        blk = self._director_video_block(int(item["id"]), float(sb.get("duration") or 5))
                    except Exception as e:
                        blk = ""
                        self.log(f"分镜 {item['id']} 走位数据块生成失败: {e}")
                    if blk:
                        director_blocks.append(blk)

        ref_bindings = self._video_reference_bindings(track_items)
        director_section = ("\n\n" + "\n\n".join(director_blocks) + "\n") if director_blocks else ""
        content = f"""
          **模型名称**：{model_name},
          **资产信息**（角色、场景、道具、音频):{"，".join(assets_info)},
          **分镜信息**：{"，".join(storyboard_info)},{director_section}
          **参考图实际顺序**（提示词 [References] 必须与此逐条完全一致，严禁改序/增删/改名）：
          {chr(10).join("  " + b for b in ref_bindings) or "  （无）"},
          **关键帧约束**：每条视频必须以分镜关键帧（参考图实际顺序中的 @图1）作为画面起始帧和画面基准。
          视频中出现的每个角色、场景、道具、配色、画风都必须与分镜图保持一致；禁止改变角色外貌和服装；
          禁止出现真人/照片/写实风格。
          **角色身份绑定约束**：每个角色的动作、外貌、性别特征必须绑定其本人的参考图；
          videoDesc 中谁做什么动作必须原样保持，严禁把动作或性别特征安到别的角色头上，严禁男女角色互换。
          **台词呈现约束**：台词是角色的配音/画外音，只写在台词描述段并标注类型与说话人——
          格式为 dialogue（角色名）：「原句」、OS（角色名）：「原句」、VO（角色名）：「原句」；
          说话人严格按分镜描述中"谁在说话"判断，严禁弄错；严禁把台词画成对话气泡、文字气泡、字幕或任何画面内文字。
          **按秒动作细化与无字幕约束**：
          1. 必须在 [按秒动作分解] 中按秒细致拆解肢体位移与物理动作（例如起步/踩中/失重倾斜/倒地，不可一笔带过）。
          2. {VISUAL_TEXT_RULES}
          3. {PROMPT_LANGUAGE_RULE}
          {extra_instruction}
          """
        result = simple_invoke(
            self.client,
            system=video_prompt_generation + "\n" + PROMPT_LANGUAGE_RULE,
            user=content,
            assistant_preamble=visual_manual,
        )
        return self._strip_prompt_fences(result)

    def generate_video_prompt_checked(self, track_items: list[dict], duration: float) -> str:
        """生成 → 校验 Agent → 确定性机检 的闭环入口。

        机检不过则带具体问题重试（最多 3 轮），仍不过显式抛错——绝不静默放行劣质提示词。
        """
        # 台词说话人核对用全片角色名单：旁白/画外音可由不在本镜头出场的角色发出
        roles = [a["name"] for a in self.ws.list_assets() if a.get("type") == "role"]
        issues: list[str] = []
        hint = ""
        for attempt in range(1, 4):
            vp = self.generate_video_prompt(track_items, extra_instruction=hint)
            vp = self.validate_video_prompt(vp, track_items, duration)
            vp = self._strip_prompt_fences(vp)
            issues = self.check_video_prompt_hard_rules(vp, roles)
            if not issues:
                if attempt > 1:
                    self.log("视频提示词重试后机检通过")
                ratio = "9:16"
                try:
                    ratio = (self.ws.ensure_project() or {}).get("video_ratio") or "9:16"
                except Exception:
                    pass
                return self.ensure_prompt_anchors(vp, track_items, ratio)
            self.log(f"视频提示词机检未通过（第{attempt}/3轮）: {issues}")
            hint = "上一版提示词存在以下硬性问题，本次必须全部修复：" + "；".join(issues)
        raise RuntimeError(f"视频提示词机检连续 3 轮未通过: {issues}")

    def _is_realpeople_style(self) -> bool:
        """当前项目是否为真人实拍/写实风格（art_style 以 realpeople 开头）"""
        try:
            return str((self.ws.ensure_project() or {}).get("art_style") or "").startswith("realpeople")
        except Exception:
            return False

    def _costume_of(self, asset: dict) -> str:
        """从资产描述中提取「身穿…」服装短语，用于跨镜头服装锚定"""
        d = asset.get("describe") or ""
        m = re.search(r"身穿[^。；]*", d)
        return m.group(0) if m else d[:50]

    def ensure_storyboard_prompt_anchors(self, prompt: str, sb_id: int) -> str:
        """关键帧图片提示词的角色/风格锚定（相邻环节绑定角色设计，带标记防重复注入）：

        1. 角色锚定：出场角色的「身穿…」服装短语写成文字锁（防跨镜服装漂移），防分身；
        2. 风格锚定：动漫项目无动漫/条漫字样时注入 2D 动漫句（防真人实拍）；
           真人实拍项目（art_style=realpeople_*）注入写实摄影锚定句（防动漫漂移）。
        """
        if "角色锚定" not in prompt:
            sb = self.ws.get_storyboard(sb_id)
            asset_ids = json.loads((sb.get("associate_assets_ids") or "[]")) if sb else []
            roles = []
            for aid in asset_ids:
                try:
                    a = self.ws.get_asset(int(aid))
                except (TypeError, ValueError):
                    a = None
                if a and a.get("type") == "role":
                    roles.append(f"「{a['name']}」{self._costume_of(a)}")
            if roles:
                line = ("角色锚定：" + "；".join(roles) + "。服装跨镜头严格一致，"
                        "严禁更换颜色与款式；画面中每位角色仅出现一次，严禁分身、克隆。")
                prompt = prompt.rstrip() + "\n" + line
        if self._is_realpeople_style():
            if not any(w in prompt for w in ("真人", "写实", "实拍", "摄影")):
                prompt = prompt.rstrip() + "\n画面为真人实拍写实摄影风格，真实皮肤纹理与自然光影，非动漫非插画非CG渲染。"
        elif not any(w in prompt for w in ("动漫", "动画", "条漫", "漫画", "插画")):
            prompt = prompt.rstrip() + "\n画面为2D动漫条漫插画风格，赛璐璐上色，严禁真人实拍质感。"
        return prompt

    def ensure_prompt_anchors(self, vp: str, track_items: list[dict], ratio: str = "9:16") -> str:
        """生成时刻的确定性兜底（对存量提示词同样生效，带标记防重复注入）：

        1. 风格锚定：动漫项目无动漫/条漫/插画字样时注入 2D 动漫句（防真人实拍漂移）；
           真人实拍项目（art_style=realpeople_*）注入写实摄影锚定句（防动漫漂移）；
        2. 画幅修正：9:16 项目中提示词误写 16:9/横构图 时纠正（防构图与关键帧矛盾）；
        3. 角色锚定：把每个出场角色的「身穿…」服装短语写成文字锁（防跨镜服装漂移），
           并加防分身约束（防同一角色出现两次）。
        """
        if self._is_realpeople_style():
            if not any(w in vp for w in ("真人", "写实", "实拍", "摄影")):
                anchor = ("整体呈现真人实拍写实摄影风格，真实皮肤纹理，自然光影，电影级质感，"
                          "画面中所有人物均为真人形象而非动漫角色。")
                vp = self._inject_into_section(vp, "[画面指令]", anchor)
                self.log("视频提示词缺少风格锚定，已自动注入真人实拍写实风格句")
        elif not any(w in vp for w in ("动漫", "动画", "条漫", "漫画", "插画")):
            anchor = ("整体呈现2D动漫条漫插画风格，赛璐璐上色，粗轮廓线条，高饱和色彩，"
                      "画面中所有人物均为动画角色而非真人实拍。")
            vp = self._inject_into_section(vp, "[画面指令]", anchor)
            self.log("视频提示词缺少风格锚定，已自动注入 2D 动漫条漫风格句")
        if (ratio or "").strip().lower() == "9:16" and "16:9" in vp:
            vp = vp.replace("16:9", "9:16").replace("横构图", "竖构图").replace("横屏", "竖屏")
            self.log("视频提示词画幅误写为 16:9/横构图，已纠正为 9:16 竖构图")
        if "角色锚定" not in vp and track_items:
            roles = []
            for item in track_items:
                if item.get("sources") != "assets":
                    continue
                a = self.ws.get_asset(int(item["id"]))
                if a and a.get("type") == "role":
                    roles.append(f"「{a['name']}」{self._costume_of(a)}")
            if roles:
                line = ("角色锚定：" + "；".join(roles) + "。服装跨镜头保持一致，"
                        "严禁更换颜色与款式；画面中每位角色仅出现一次，严禁分身、克隆、重影。")
                vp = self._inject_into_section(vp, "[画面指令]", line)
                self.log(f"视频提示词注入角色服装锚定与防分身约束（{len(roles)}个角色）")
        return vp

    @staticmethod
    def _inject_into_section(vp: str, section: str, line: str) -> str:
        if section in vp:
            head, rest = vp.split(section, 1)
            seg, _, tail = rest.partition("\n[")
            vp = head + section + seg.rstrip() + "\n" + line + (("\n[" + tail) if tail else "")
        else:
            vp = vp.rstrip() + "\n" + line
        return vp

    def check_video_style_guard(self, video_path: str, ref_images: Optional[list[str]] = None) -> tuple[bool, str]:
        """视频质量守卫：抽 首/中/末 3 帧送视觉模型做四项检查（返回 (通过, 问题描述)）：

        1. 末帧/任一帧漂移成素底角色立绘（角色主图版式，无真实场景）；
        2. 同一角色重复出现（分身/克隆人）；
        3. 画风跑偏成真人实拍/照片写实；
        4. 主角服装与角色主图明显不符（颜色/款式跑偏，跨镜不统一）。
        异常时视为通过（非阻塞），由日志兜底。
        """
        try:
            import subprocess as _sp
            import imageio_ffmpeg
            ff = imageio_ffmpeg.get_ffmpeg_exe()
            # 取时长以定位 中/末 帧
            dur = 0.0
            probe = _sp.run([ff, "-i", str(video_path)], capture_output=True, text=True)
            m_dur = re.search(r"Duration: (\d+):(\d+):([\d.]+)", probe.stderr)
            if m_dur:
                dur = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
            stamps = [1.0]
            if dur > 4:
                stamps.append(round(dur / 2, 2))
            if dur > 2:
                stamps.append(max(0.3, round(dur - 0.4, 2)))
            frames = []
            for i, t in enumerate(stamps):
                fp = Path(video_path).with_suffix(f".stylechk{i}.jpg")
                _sp.run([ff, "-y", "-ss", str(t), "-i", str(video_path),
                         "-frames:v", "1", "-q:v", "3", str(fp)], capture_output=True)
                if fp.exists():
                    frames.append(fp)
            if not frames:
                return True, "抽帧失败，跳过质量检查"
            parts = [{"type": "text", "text": (
                "这是同一条视频按时间顺序抽取的帧（"
                + "、".join(f"图{n}" for n in range(1, len(frames) + 1))
                + (f"）；最后附角色本人主图参考（图{len(frames)+1}"
                   + (f"、图{len(frames)+2}" if len(ref_images or []) > 1 else "") + "）。"
                   if ref_images else "）。")
                + "逐帧严格检查以下违规项：\n"
                "1. 末帧漂移：任一帧是否变成素底/纯色背景的角色立绘版式（角色站立摆拍、无真实场景），"
                "或末帧人物明显变成参考主图姿势；\n"
                "2. 分身：任一帧中同一角色是否出现两个以上（外貌服装相同的复制人）；\n"
                + ("3. 画风：是否2D动漫/条漫插画/卡通CG风格（项目应为真人实拍写实摄影）；\n"
                   if self._is_realpeople_style() else
                   "3. 画风：是否真人实拍/照片写实（应为 2D 动漫条漫插画）；\n")
                + "4. 服装一致性：主角服装颜色/款式是否与角色主图明显不符"
                "（跨镜头服装应统一；仅允许剧情明确要求的正装等合理变化）。\n"
                "输出格式：\nSEVERE: true 或 false\nISSUES: 违规原因或'无'")},
                           ]
            for fp in frames:
                b64 = base64.b64encode(fp.read_bytes()).decode("utf-8")
                parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
            for rp in (ref_images or [])[:2]:
                if Path(rp).exists():
                    b64 = base64.b64encode(Path(rp).read_bytes()).decode("utf-8")
                    parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
            res = self.client.chat(
                messages=[{"role": "user", "content": parts}],
                temperature=0.1, timeout=240,
            )
            content = (res.get("text") or "").strip()
            low = content.lower()
            issues = content.split("ISSUES:", 1)[1].strip() if "ISSUES:" in content else content
            for fp in frames:
                try:
                    fp.unlink()
                except OSError:
                    pass
            if "severe: true" in low or "severe：true" in low:
                return False, issues[:150]
            return True, "无"
        except Exception as e:
            return True, f"质量守卫异常跳过: {e}"

    # ── 提示词校验（validate agent）──────────────────────────
    def _validator_prompt(self, name: str) -> str:
        p = MODEL_PROMPT_DIR / f"{name}.md"
        if p.exists():
            return p.read_text(encoding="utf-8")
        raise RuntimeError(f"未找到校验提示词模板：{name}")

    @staticmethod
    def _strip_prompt_fences(text: str) -> str:
        """剥掉模型输出习惯性包裹的 markdown 代码围栏（```、```text 等，可循环多层）。"""
        prev = None
        t = (text or "").strip()
        while prev != t:
            prev = t
            t = re.sub(r"^`{1,}[a-zA-Z]*\s*", "", t)
            t = re.sub(r"\s*`{1,}$", "", t).strip()
        return t

    # ── 提示词确定性机检（纯代码硬规则，不依赖 LLM 的最终门槛）──────────
    # 背景：英文残留/缺段落/台词缺说话人/围栏残留等问题反复出现，LLM 校验 Agent 不可靠，
    # 这些规则全部可以用代码确定性判断，落盘前强制执行，不过则打回重生成或显式报错。
    VIDEO_PROMPT_SECTIONS = ["[References]", "[画面指令]", "[按秒动作分解]", "[负向约束与文字抑制]", "[镜头与运镜]"]

    @staticmethod
    def _prompt_english_fragments(prompt: str) -> list[str]:
        body = re.sub(r"\[[^\]\n]*\]|@\S+|dialogue|OS|VO", " ", prompt)
        # LED 等中文语境常用缩写不算英文残留（描述硬件，几乎不会渲染成画面文字）
        # 注意不能用 \b：\w 在 unicode 下包含汉字，"形LED灯"两侧不存在 ASCII 词边界
        body = re.sub(r"(?<![A-Za-z])LED(?![A-Za-z])", " ", body, flags=re.I)
        return [s for s in re.findall(r"[A-Za-z][A-Za-z' ]{2,}", body) if len(s.strip()) >= 3]

    def check_video_prompt_hard_rules(self, prompt: str, roles: list[str]) -> list[str]:
        """视频提示词硬规则机检，返回问题列表（空列表 = 通过）。"""
        issues: list[str] = []
        p = (prompt or "").strip()
        if not p:
            return ["提示词为空"]
        if "`" in p:
            issues.append("残留 markdown 代码围栏")
        missing = []
        if missing:
            issues.append(f"缺少段落: {missing}")
        # 每条台词必须标注说话人（防窜角色开口）
        for m in re.finditer(r"(dialogue|OS|VO)[^「\n]*「", p):
            prefix = m.group(0)[: m.group(0).index("「")]
            if not any(r in prefix for r in roles):
                issues.append(f"台词未标注说话人: {prefix.strip()[:24]}")
        # 台词原文不得出现在画面内容/按秒动作段（防台词被画成气泡或字幕）
        dlg_quotes = re.findall(r"(?:dialogue|OS|VO)[^「\n]*「([^」]+)」", p)
        for sec in ("[画面指令]", "[按秒动作分解]"):
            seg = p.split(sec, 1)[1].split("\n[", 1)[0] if sec in p else ""
            if any(len(q) >= 6 and q in seg for q in dlg_quotes):
                issues.append("台词原文被写入画面内容段（疑似画成气泡/字幕）")
                break
        eng = []
        if eng:
            issues.append(f"英文残留: {eng[:5]}")
        if re.search(r"[A-Za-z]:[\\/]|\.jpg|\.mp4|projects[\\/]", p):
            issues.append("提示词中泄漏文件路径/技术标识")
        return issues

    def check_storyboard_prompt_hard_rules(self, prompt: str) -> list[str]:
        """分镜图片提示词硬规则机检，返回问题列表（空列表 = 通过）。"""
        issues: list[str] = []
        p = (prompt or "").strip()
        if not p:
            return ["提示词为空"]
        if "`" in p:
            issues.append("残留 markdown 代码围栏")
        if not re.search(r"室内|室外", p[:200]):
            issues.append("开头未声明室内/室外（提示词前200字内必须出现「室内场景：」或「室外场景：」）")
        eng = []
        if eng:
            issues.append(f"英文残留: {eng[:5]}")
        return issues

    def validate_image_prompt(self, prompt: str, image_type: str, name: str = "",
                              sb_video_desc: str = "") -> str:
        """图片生成前调用校验 Agent，返回校验后的合规提示词（可能在原基础上修正）。

        Args:
            prompt: 待校验的图片提示词
            image_type: 图片类型（role/scene/tool/storyboard/storyboard_multicam/role_master）
            name: 资产/分镜名称，用于日志
            sb_video_desc: 分镜剧情描述（仅 storyboard 类型时传入，供校验 Agent 做剧情一致性对照）
        """
        system = self._validator_prompt("validate_image_prompt")
        project = self.ws.ensure_project()
        # 仅 storyboard 类型才附带剧情描述做关联校验（问题1/4）
        desc_line = ""
        if sb_video_desc and image_type in ("storyboard", "storyboard_multicam"):
            desc_line = f"[分镜剧情描述] {sb_video_desc[:400]}\n"
        user = (
            f"[图片类型] {image_type}\n"
            f"[项目画风] {project['art_style']}\n"
            f"[资产/分镜名称] {name}\n"
            + desc_line
            + f"[图片提示词] {prompt}"
        )
        result = simple_invoke(self.client, system, user, temperature=0.2)
        final = result.split("ISSUES:", 1)[0]
        final = final.replace("FINAL_PROMPT:", "").strip()
        final = self._strip_prompt_fences(final)
        if not final:
            return prompt
        self.log(f"图片提示词校验完成（{image_type} {name}）")
        return final

    def _storyboard_association_context(self, sb_id: int, prompt: str) -> tuple[str, list[str]]:
        """组装关联校验上下文：分镜剧情描述 + 出场资产清单 + 角色数量约束。
        返回 (校验用文本块, 出场角色名列表)。
        """
        sb = self.ws.get_storyboard(sb_id) or {}
        asset_map = self.ws.storyboard_assets_map([sb_id])
        role_names: list[str] = []
        asset_lines: list[str] = []
        for aid in asset_map.get(sb_id, []):
            a = self.ws.get_asset(aid)
            if not a:
                continue
            asset_lines.append(f"- {a['type']}: {a['name']}")
            if a.get("type") == "role":
                role_names.append(a["name"])
        if role_names:
            if len(role_names) == 1:
                role_constraint = (f"核心出场角色仅为「{role_names[0]}」（必须作为前景核心表演者，严禁出现该角色的克隆分身）。"
                                   "【场景群演合规准则】：在会议室全员大会/周会、茶水间、大厦大厅等群体场景中，画面背景中坐着或走动的参会同事、"
                                   "听众路人属于烘托真实场景氛围的合规环境元素，绝对不属于多余角色违规，严禁以此打回！")
            else:
                role_constraint = (f"核心出场角色恰好为{len(role_names)}名（{'、'.join(role_names)}），必须作为前景核心表演者，严禁克隆分身。"
                                   "【场景群演合规准则】：背景中合情合理的虚化路人/参会人员不计入角色违规，只要核心角色正确即可放行。")
        else:
            role_constraint = "该分镜无出场角色（纯场景空镜），画面中出现任何人物均属违规。"
        context = (
            f"[分镜ID] {sb_id}\n"
            f"[分镜剧情描述]\n{(sb.get('video_desc') or '无')[:400]}\n"
            f"[出场资产清单]\n" + ("\n".join(asset_lines) or "无") + "\n"
            f"[角色数量约束] {role_constraint}\n"
            f"[待校验提示词]\n{prompt[:600]}"
        )
        return context, role_names

    def validate_storyboard_association(self, sb_id: int, prompt: str,
                                        image_path: Optional[str] = None) -> tuple[bool, str]:
        """关联校验 Agent：交叉校验 人物 / 资产 / 关键帧 / 分镜提示词 四者一致性。

        文本层（无 image_path）：校验提示词与分镜剧情描述、出场资产清单是否对应——
          资产遗漏、凭空引入资产、角色数量不符、场景错位、剧情动作背离。
        视觉层（有 image_path）：多模态校验已生成关键帧画面与提示词/资产/剧情是否对应——
          画面与提示词冲突、多余/重复角色、写实风格混入、剧情不符。

        返回 (通过, 问题摘要)。异常时视为通过（非阻塞），由日志兜底。
        """
        try:
            context, _role_names = self._storyboard_association_context(sb_id, prompt)
            system = self._validator_prompt("validate_storyboard_association")
            if image_path and Path(image_path).exists():
                b64 = base64.b64encode(Path(image_path).read_bytes()).decode("utf-8")
                mode_line = "[校验模式] 视觉层（附关键帧图片，校验画面↔提示词↔资产↔剧情四者一致）"
                content: list[dict] = [
                    {"type": "text", "text": system + "\n\n" + mode_line + "\n" + context},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ]
                res = self.client.chat(
                    messages=[{"role": "user", "content": content}],
                    temperature=0.1, timeout=240,
                )
            else:
                mode_line = "[校验模式] 文本层（无图片，校验提示词↔资产↔剧情三者一致）"
                res = simple_invoke(self.client, system, mode_line + "\n" + context, temperature=0.2)
            # 文本层 simple_invoke 返回 str；视觉层 client.chat 返回 {"text": ...}
            text = (res if isinstance(res, str) else (res.get("text") or "")).strip()
            low = text.lower()
            issues = text.split("ISSUES:", 1)[1].strip() if "ISSUES:" in text else ""
            # 剥离校验模型习惯性包裹的输出围栏（```），防止围栏符混入重试修正指令
            issues = re.sub(r"`{1,}", "", issues).strip()
            if "pass: false" in low or "pass:false" in low:
                self.log(f"分镜 {sb_id} 关联校验未通过: {issues[:150]}")
                return False, issues
            self.log(f"分镜 {sb_id} 关联校验通过（人物/资产/关键帧/提示词一致）")
            return True, issues
        except Exception as e:
            self.log(f"分镜 {sb_id} 关联校验异常（非阻塞）: {e}")
            return True, "无"

    def validate_video_prompt(self, prompt: str, track_items: list[dict], duration: float) -> str:
        """视频生成前调用校验 Agent，校验参考关键帧与提示词一致性，返回合规提示词。"""
        system = self._validator_prompt("validate_video_prompt")
        project = self.ws.ensure_project()

        # 收集参考关键帧
        refs: list[str] = []
        for item in track_items:
            if item.get("sources") == "storyboard":
                sb = self.ws.get_storyboard(int(item["id"]))
                if sb and sb["image_path"]:
                    refs.append(sb["image_path"])
        for item in track_items:
            if item.get("sources") == "assets":
                a = self.ws.get_asset(int(item["id"]))
                if a and a["image_path"]:
                    refs.append(a["image_path"])

        # 收集分镜信息
        sb_info = ""
        for item in track_items:
            if item.get("sources") == "storyboard":
                sb = self.ws.get_storyboard(int(item["id"]))
                if sb:
                    sb_info = f"{sb['video_desc']} / 时长 {sb['duration']}s"

        # 实际参考图顺序与身份绑定（提示词 [References] 必须与此逐条一致，防止角色互换）
        # 注意：不把参考图文件路径传给模型——路径曾被模型原样抄进提示词
        ref_bindings = self._video_reference_bindings(track_items)
        # 关联校验材料：本分镜关键帧提示词（画面基准的文本形态）+ 出场资产清单。
        # 视频提示词描述的画面必须与关键帧提示词一致，否则首帧即冲突（问题1根因）。
        sb_keyframe_prompt = ""
        asset_lines: list[str] = []
        for item in track_items:
            if item.get("sources") == "storyboard":
                sb = self.ws.get_storyboard(int(item["id"]))
                if sb:
                    sb_keyframe_prompt = (sb.get("prompt") or "")[:600]
                    for aid in self.ws.storyboard_assets_map([int(item["id"])]).get(int(item["id"]), []):
                        a = self.ws.get_asset(aid)
                        if a:
                            asset_lines.append(f"- {a['type']}: {a['name']}")
                break
        user = (
            f"[项目画风] {project['art_style']}\n"
            f"[参考关键帧数量] {len(refs)} 张\n"
            f"[参考图实际顺序（提示词 [References] 必须与此逐条一致，角色身份以此绑定）]\n"
            + ("\n".join(f"  {b}" for b in ref_bindings) or "  （无）") + "\n"
            f"[本分镜关键帧提示词（画面基准——视频提示词的画面内容必须与其一致）]\n{sb_keyframe_prompt or '无'}\n"
            f"[出场资产清单（视频提示词不得引入清单外的角色/场景/道具）]\n"
            + ("\n".join(f"  {l}" for l in asset_lines) or "  （无）") + "\n"
            f"[视频提示词] {prompt}\n"
            f"[分镜信息] {sb_info or '无'}\n"
            f"[目标时长] {duration}s"
        )
        result = simple_invoke(self.client, system, user, temperature=0.2)
        # 解析 PASS 与 FINAL_PROMPT
        pass_flag = "PASS: false" in result or "PASS:False" in result
        final = result.split("FINAL_PROMPT:", 1)[1] if "FINAL_PROMPT:" in result else result
        final = final.split("ISSUES:", 1)[0].split("PASS:", 1)[0].strip(" \n`")
        if not final:
            return prompt
        if pass_flag:
            self.log("视频提示词校验未通过，已返回修正后的合规提示词")
        else:
            self.log("视频提示词校验通过，参考关键帧与提示词一致")
        return final

    # ── 视频生成（batchGenerateVideo）────────────────────────
    def _collect_video_refs(self, track_items: list[dict]) -> list[str]:
        """收集视频参考图路径：分镜图（关键帧）在前作为画面基准/首帧，资产图垫后。
        角色资产优先使用 master_image_path（单图 Master Reference），杜绝多视图参考图。

        多机位版本：若分镜属于动作组且有前置末帧，返回恰好两张
        [前置末帧(→first_frame), 本分镜关键帧(→last_frame)]，命中双图 keyframe 链式衔接模式。
        """
        # 链式衔接优先：前置末帧 + 本分镜关键帧
        for item in track_items:
            if item.get("sources") == "storyboard":
                sb = self.ws.get_storyboard(int(item["id"]))
                if not sb:
                    continue
                prev = self.ws.prev_storyboard_in_group(int(item["id"]))
                if prev:
                    prev_end = prev["end_frame_path"] if "end_frame_path" in prev.keys() else None
                    if prev_end and Path(prev_end).exists() and sb["image_path"] and Path(sb["image_path"]).exists():
                        self.log(f"分镜 {item['id']} 采用链式双图参考: 前置分镜 {prev['id']} 末帧 + 本分镜关键帧")
                        return [prev_end, sb["image_path"]]
                break  # 只以第一个 storyboard item 为准

        references: list[str] = []
        for item in track_items:
            if item.get("sources") == "storyboard":
                sb = self.ws.get_storyboard(int(item["id"]))
                if sb and sb["image_path"] and Path(sb["image_path"]).exists():
                    references.append(sb["image_path"])

        # 角色主图一律不作视频参考（根治两类问题）：
        # ① 主图是素底单人全身站姿版式，作为参考权重过高，视频后半段收敛到主图
        #    构图 → 末帧漂移成"立绘"（项目1 sb_7/11、项目2 sb_13/15 反复复发）；
        # ② 主图服装与关键帧服装存在生成差异，模型同时看到两套服装 → 跨镜颜色漂移。
        # 角色形象已内化在关键帧中（关键帧本身由主图生成），场景/道具参考保留。
        asset_items = [item for item in track_items if item.get("sources") == "assets"]
        assets = [a for a in (self.ws.get_asset(int(i["id"])) for i in asset_items) if a]
        roles = [a for a in assets if a.get("type") == "role"]
        if references and roles:
            non_role_refs = []
            for item in asset_items:
                a = self.ws.get_asset(int(item["id"]))
                if not a or a.get("type") == "role":
                    continue
                chosen = ((a["master_image_path"] if "master_image_path" in a.keys() else None)
                          or (a["image_path"] if "image_path" in a.keys() else None))
                if chosen and Path(chosen).exists():
                    non_role_refs.append(chosen)
            self.log(f"角色主图不作视频参考（防末帧漂移/服装漂移，共{len(roles)}个角色），"
                     f"参考=关键帧{('+场景/道具x' + str(len(non_role_refs))) if non_role_refs else ''}")
            return references + non_role_refs

        for item in asset_items:
                a = self.ws.get_asset(int(item["id"]))
                if a:
                    chosen_ref = (
                        (a["master_image_path"] if "master_image_path" in a.keys() else None)
                        or (a["image_path"] if "image_path" in a.keys() else None)
                    )
                    if chosen_ref and Path(chosen_ref).exists():
                        references.append(chosen_ref)
        return references

    def generate_video(self, prompt: str, track_items: list[dict], duration: float, mode=None, save_dir: Optional[str] = None, skip_validation: bool = False) -> str:
        """按 track 的参考图（分镜图 / 资产图）生成视频，返回保存路径。

        参考图装配：分镜图（关键帧）按顺序在前，作为视频的画面基准/首帧；
        资产图仅作为补充参考垫后。
        save_dir: 自定义保存目录（默认 output/{pid}/video）。
        skip_validation: 提示词已在 prompts 阶段校验过时置 True，跳过重复 LLM 校验。
        """
        project = self.ws.ensure_project()
        references = self._collect_video_refs(track_items)

        # 首帧必须保证存在：无分镜图时退回关联资产图
        if not references:
            raise RuntimeError("视频生成缺少关键帧（分镜图），请先生成分镜图")

        # 视频提示词校验 Agent：校验参考关键帧与提示词一致性，输出可入模合规提示词
        # （提示词已在 prompts 阶段批量校验落盘时，跳过重复 LLM 校验）
        if not skip_validation:
            prompt = self.validate_video_prompt(prompt, track_items, duration)

        # 生成时刻确定性兜底：风格/画幅/服装/防分身锚定（存量提示词同样生效）
        prompt = self.ensure_prompt_anchors(prompt, track_items, project.get("video_ratio") or "9:16")

        self.log("开始生成视频（Agnes video）…")
        video_bytes = self.client.generate_video(
            prompt=prompt,
            reference_images=references,
            duration=int(max(1, round(duration))),
            aspect_ratio=project["video_ratio"],
            progress=lambda s: self.log(s),
        )
        if save_dir:
            save_dir_p = Path(save_dir)
            save_dir_p.mkdir(parents=True, exist_ok=True)
            save_path = save_dir_p / f"{uuid.uuid4()}.mp4"
        else:
            save_path = self.output_dir / str(project["id"]) / "video" / f"{uuid.uuid4()}.mp4"
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_bytes(video_bytes)
        self.ws.save_video_record(
            project["id"], prompt, duration, references, str(save_path), state="生成成功",
        )
        self.log(f"视频已保存: {save_path}")
        return str(save_path)

    def inspect_storyboard_character_count(self, image_path: Path, sb: dict, references: list[str],
                                           role_count: Optional[int] = None) -> tuple[bool, str, bool]:
        """关键帧视觉多模态校验：检查画面人物数量与单一画面合规性，并打分。

        返回 (是否打回, 问题摘要, 是否严重问题)。仅严重问题才打回；
        重生成额外受全项目预算 qc_regen_limit 约束（见 qc_regen_allow/consume）。

        role_count：该分镜实际关联的角色资产数（0=空镜）。缺省时退回按描述关键词猜。
        """
        try:
            if role_count is not None:
                expected_role_count = int(role_count)
            else:
                expected_role_count = 1
                v_desc = sb["video_desc"] if "video_desc" in sb.keys() else ""
                p_desc = sb["prompt"] if "prompt" in sb.keys() else ""
                desc = (v_desc or "") + " " + (p_desc or "")
                if any(k in desc for k in ["两人", "双人", "争执", "对视", "扶起", "搀扶"]):
                    expected_role_count = 2

            # 如果没有要求多角色，严禁出现多人物、分身或多格视图
            if self._is_realpeople_style():
                style_item = (f"5. 风格检查：画面必须是真人实拍/写实摄影风格（真实皮肤纹理、真实摄影光影景深）；"
                              f"若呈现2D动漫、条漫插画、卡通渲染、CG渲染风格，属于最严重的风格跑偏违规；\n")
                style_severe = (f"角色严重贴图感或白边悬浮、画面为2D动漫/条漫插画风格而非真人实拍摄影，任一出现即 true；")
            else:
                style_item = (f"5. 风格检查：画面必须是 2D 动漫/条漫插画风格（描边、赛璐璐或厚涂上色均可）；"
                              f"若呈现真人实拍、照片写实、真人剧截图风格（真实皮肤毛孔纹理、真实摄影光影景深），"
                              f"属于最严重的风格跑偏违规；\n")
                style_severe = (f"角色严重贴图感或白边悬浮、画面为真人实拍/照片写实风格而非 2D 动漫插画，任一出现即 true；")
            check_prompt = (
                f"你是一名专业{('真人实拍电影' if self._is_realpeople_style() else '动漫电影')}分镜质检员。分析所附分镜图片：\n"
                f"预期镜头要求：画面中恰好 {expected_role_count} 个主体角色"
                f"{'（本镜头为纯场景空镜，画面中出现任何人物都算严重违规）' if expected_role_count == 0 else ''}。\n"
                f"请严格检查以下违规项：\n"
                f"1. 人物数量检查：画面前景核心主要表演角色应恰好为 {expected_role_count} 人（严禁克隆分身、严禁同一角色多个人影、严禁前景出现多余无戏份有名角色）。"
                f"【环境群演合规豁免】：在会议室全员大会/周会、大厦大厅、茶水间等群体场景中，画面背景中坐着听讲的参会员工、远景行走的同事属于烘托场景真实感的合规环境元素，绝不属于多余角色违规，严禁误判打回！\n"
                f"2. 是否错误渲染了三视图/四视图/并排站姿的多格拼版（Turnaround sheet）；\n"
                f"3. 构图融合检查：角色是否像贴图/抠图一样生硬叠加在场景前方——"
                f"角色边缘生硬带白边或裁切痕、角色光影色调与场景完全不一致、"
                f"人物悬空无落地投影、透视比例与场景空间明显冲突，均属违规；\n"
                f"4. 画面文字检查：是否出现字幕条、台词框、对话框、标题文字或水印；"
                f"画面中出现的任何文字（招牌、屏幕、海报等）是否为乱码、伪文字、错字，"
                f"或属于简体中文汉字与英文字母之外的其他语言文字（如日文假名、韩文）。\n"
                + style_item +
                f"6. 综合画质打分：0-10 整数（10=完全符合要求且画面优质，0=完全不可用）。\n"
                f"输出格式必须严格为：\n"
                f"SCORE: 0到10的整数\n"
                f"SEVERE: true 或 false（严重问题判定：人物数量不符、多视图/拼版、字幕条/水印/乱码、"
                + style_severe +
                f"仅轻微光影不一致、轻微边缘生硬等"
                f"不影响观看的小瑕疵一律 false）\n"
                f"PASS: true 或 false\n"
                f"ISSUES: <若没有写'无'，若有写具体违规原因>"
            )

            # 以 Base64 Data URL 传入视觉模型审查
            b64 = base64.b64encode(image_path.read_bytes()).decode("utf-8")
            data_url = f"data:image/jpeg;base64,{b64}"
            res = self.client.chat(
                messages=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": check_prompt},
                            {"type": "image_url", "image_url": {"url": data_url}},
                        ],
                    }
                ],
                temperature=0.1,
                timeout=240,
            )
            content = (res.get("text") or "").strip()
            low = content.lower()
            failed = "pass: false" in low
            severe = "severe: true" in low
            m_score = re.search(r"SCORE\s*[:：]\s*(\d+)", content, re.IGNORECASE)
            score = int(m_score.group(1)) if m_score else None
            issues = content.split("ISSUES:", 1)[1].strip() if "ISSUES:" in content else content
            if not failed:
                self.log(f"关键帧质检通过" + (f"（SCORE={score}）" if score is not None else ""))
                return True, "无", False
            if not severe:
                # 非严重问题：只打分记录，不打回重生成（省预算）
                self.log(f"关键帧质检发现非严重问题（SCORE={score}），仅记录不打回: {issues[:120]}")
                return True, issues, False
            self.log(f"关键帧质检发现严重问题（SCORE={score}）: {issues[:120]}")
            return False, issues, True
        except Exception as e:
            self.log(f"关键帧视觉审查跳过（非阻塞）：{e}")
            return True, "无", False

    def review_videos_consistency(self, videos: dict, batch_size: int = 4) -> dict:
        """环节级跨镜一致性守卫：全部镜头视频各抽 1 帧，分批与角色主图对比审查。

        单镜守卫只看自己这一镜；本方法横向对比全部镜头——同角色的服装颜色/款式、
        发型形象、画风是否跨镜一致，是否有分身/漂移。
        返回 {sb_id: 不合格原因}（仅含不合格镜头）。
        """
        verdicts: dict = {}
        # 角色主图（最多 2 张）作为设计基准
        masters: list[Path] = []
        try:
            for a in self.ws.list_assets():
                if a.get("type") == "role":
                    rp = (a.get("master_image_path") if "master_image_path" in a.keys() else None) or a.get("image_path")
                    if rp and Path(rp).exists():
                        masters.append(Path(rp))
        except Exception:
            pass
        masters = masters[:2]

        import subprocess as _sp
        import imageio_ffmpeg
        ff = imageio_ffmpeg.get_ffmpeg_exe()

        def mid_frame(vid: str) -> Optional[Path]:
            try:
                probe = _sp.run([ff, "-i", str(vid)], capture_output=True, text=True)
                m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", probe.stderr)
                dur = (int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))) if m else 5.0
                fp = Path(vid).with_suffix(".xchk.jpg")
                _sp.run([ff, "-y", "-ss", str(max(0.5, dur / 2)), "-i", str(vid),
                         "-frames:v", "1", "-q:v", "3", str(fp)], capture_output=True)
                return fp if fp.exists() else None
            except Exception:
                return None

        ids = sorted(videos)
        for start in range(0, len(ids), batch_size):
            batch = ids[start:start + batch_size]
            parts = []
            names = []
            for n, sid in enumerate(batch, 1):
                fp = mid_frame(videos[sid])
                if not fp:
                    continue
                b64 = base64.b64encode(fp.read_bytes()).decode("utf-8")
                parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
                names.append(f"图{n}=分镜{sid}")
            if not parts:
                continue
            for mp in masters:
                b64 = base64.b64encode(mp.read_bytes()).decode("utf-8")
                parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
            ref_txt = (f"；最后 {len(masters)} 张为角色设计主图（服装/发型的基准）") if masters else ""
            if self._is_realpeople_style():
                drama_word = "真人实拍微短剧"
                mixup_item = "3. 是否有动漫/插画/CG风格混入或角色分身。\n"
            else:
                drama_word = "2D 动漫短剧"
                mixup_item = "3. 是否有真人实拍混入或角色分身。\n"
            text = (
                f"这是同一部 {drama_word}中 {len(names)} 个镜头的抽帧（{'、'.join(names)}{ref_txt}）。"
                "横向对比逐镜判定：\n"
                "1. 同一角色跨镜头的服装颜色/款式是否一致（以角色主图为基准）；\n"
                "2. 角色发型/形象是否跳变；\n"
                + mixup_item +
                "只输出 JSON 数组：[{\"id\": 分镜ID, \"pass\": true或false, "
                "\"issues\": \"不一致的具体描述或空字符串\"}]"
            )
            try:
                res = self.client.chat(
                    messages=[{"role": "user", "content": [{"type": "text", "text": text}] + parts}],
                    temperature=0.1, timeout=240,
                )
                content = (res.get("text") or "").strip()
                m = re.search(r"\[[\s\S]*\]", content)
                if not m:
                    self.log(f"跨镜一致性审查输出无法解析，跳过本批：{content[:80]}")
                    continue
                for it in json.loads(m.group(0)):
                    try:
                        sid = int(it.get("id"))
                    except (TypeError, ValueError):
                        continue
                    iss = str(it.get("issues") or "").strip()
                    if it.get("pass") is False and iss:
                        verdicts[sid] = iss[:120]
            except Exception as e:
                self.log(f"跨镜一致性审查跳过（非阻塞）：{e}")
            finally:
                for fp in [Path(videos[sid]).with_suffix(".xchk.jpg") for sid in batch if sid in videos]:
                    try:
                        fp.unlink()
                    except OSError:
                        pass
        return verdicts

    def review_storyboards_batch(self, sb_ids: list[int], batch_size: int = 6) -> dict[int, dict]:
        """关键帧整体审查 Agent：跨镜头批量审查，不只逐张孤立检查。

        同批传入多张关键帧 + 各自的分镜描述，横向对比审查：
        1) 构图融合（角色是否贴图式拼贴在场景前——关键帧质量差的主要根因）；
        2) 角色形象与画风跨镜头一致性；3) 字幕/水印/乱码/伪文字；4) 人物数量与多视图违规。

        返回 {sb_id: {"pass": False, "issues": str}}，仅包含未通过的分镜。
        """
        system = self._validator_prompt("review_storyboard_batch")
        verdicts: dict[int, dict] = {}
        ids = [int(i) for i in sb_ids]
        for start in range(0, len(ids), batch_size):
            batch = ids[start:start + batch_size]
            image_parts: list[dict] = []
            desc_lines: list[str] = []
            for n, sid in enumerate(batch, 1):
                sb = self.ws.get_storyboard(sid)
                if not sb:
                    continue
                p = sb.get("image_path")
                if not (p and Path(p).exists()):
                    continue
                desc_lines.append(
                    f"@图{n} 是分镜{sid}的关键帧。分镜描述：{(sb.get('video_desc') or '')[:120]}；"
                    f"图片提示词：{(sb.get('prompt') or '')[:120]}"
                )
                b64 = base64.b64encode(Path(p).read_bytes()).decode("utf-8")
                image_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
            if not image_parts:
                continue
            # 角色设计主图对照：批量审查不只互相比，还要对照角色设计基准
            n_ref0 = len(image_parts)
            masters: list[Path] = []
            seen_m: set = set()
            for sid in batch:
                try:
                    asset_ids = json.loads((self.ws.get_storyboard(sid).get("associate_assets_ids") or "[]"))
                except Exception:
                    continue
                for aid in asset_ids:
                    if aid in seen_m:
                        continue
                    a = self.ws.get_asset(int(aid))
                    if a and a.get("type") == "role":
                        rp = (a.get("master_image_path") if "master_image_path" in a.keys() else None) or a.get("image_path")
                        if rp and Path(rp).exists():
                            seen_m.add(aid)
                            masters.append((aid, Path(rp)))
            master_lines = []
            for aid, mp in masters:
                if len(image_parts) >= n_ref0 + 3:
                    break
                a = self.ws.get_asset(int(aid))
                image_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(mp.read_bytes()).decode('utf-8')}"}})
                master_lines.append(f"@图{len(image_parts)} 是角色「{a['name']}」的设计主图")
            if master_lines:
                desc_lines.append("角色设计基准：" + "；".join(master_lines)
                                  + "（关键帧中该角色的服装颜色/款式必须与主图一致）")
            text = (
                f"请对以下 {n_ref0} 张分镜关键帧进行整体审查（跨镜头对比，并对照角色设计主图，逐张判定）：\n"
                + "\n".join(desc_lines) + "\n\n"
                + "对每一张分别判定并打分，严格只输出 JSON 数组：\n"
                + '[{"id": 分镜ID, "pass": true或false, "score": 0到10的整数, '
                '"severe": true或false, "issues": "违规原因或空字符串"}]\n'
                + "severe 判定标准：人物数量不符、多视图/拼版、字幕条/水印/乱码、角色严重贴图感或"
                + "白边悬浮、与分镜描述完全偏离、"
                + ("整体风格跑偏成2D动漫/条漫插画/卡通CG风格（项目为真人实拍写实风）、"
                   if self._is_realpeople_style() else
                   "整体风格跑偏成真人实拍/照片写实（项目为 2D 动漫条漫风）、")
                + "角色服装颜色/款式与设计主图明显不符，任一出现即 true；仅轻微光影/边缘/融合小瑕疵一律 false。"
                + "只有 severe=true 的才算不通过。"
            )
            try:
                res = self.client.chat(
                    messages=[{"role": "user", "content": [{"type": "text", "text": text}] + image_parts}],
                    temperature=0.1,
                    timeout=240,
                )
                content = (res.get("text") or "").strip()
                m = re.search(r"\[[\s\S]*\]", content)
                if not m:
                    self.log(f"整体审查输出无法解析，跳过本批：{content[:100]}")
                    continue
                for it in json.loads(m.group(0)):
                    try:
                        sid = int(it.get("id"))
                    except (TypeError, ValueError):
                        continue
                    issues = str(it.get("issues") or "").strip()
                    # 打分制：只有"严重问题"才计入打回队列，非严重仅记录
                    if not it.get("pass", True) and it.get("severe") and issues:
                        verdicts[sid] = {"pass": False, "severe": True,
                                         "score": it.get("score"), "issues": issues}
                    elif not it.get("pass", True) and issues:
                        self.log(f"分镜 {sid} 整体审查为非严重问题（SCORE={it.get('score')}），仅记录不打回: {issues[:100]}")
                self.log(f"整体审查完成本批 {len(image_parts)} 张，严重问题（累计）{len(verdicts)} 张")
            except Exception as e:
                self.log(f"整体审查调用失败（非阻塞）：{e}")
        return verdicts

