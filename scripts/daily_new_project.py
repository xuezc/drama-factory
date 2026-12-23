"""通用「剧本包 → 项目」初始化脚本（每日自动化用）。

用法：
    python scripts/daily_new_project.py script_packs/示例剧本包.json

剧本包 JSON 格式（参考 script_packs/ 下示例）：
{
  "name": "项目名（不含书名号）",
  "type": "题材标签",
  "intro": "一句话剧情简介",
  "art_style": "2D_mature_urban_romance",
  "story_style": "Comedy_humor",
  "video_ratio": "9:16",
  "image_model": "agnes-image-2.5-flash",
  "video_model": "agnes-video-2.5-flash",
  "video_mode": "[\"imageReference:3\"]",
  "script_name": "剧本条目名",
  "script_content": "完整逐镜剧本 Markdown 文本",
  "assets": [ {"name":..., "type": "role|scene|tool", "describe": ...} ],
  "shots": [ {"track":..., "video_desc":..., "duration": 8,
              "asset_names": ["角色/场景/道具名"], "action_group": null} ]
}

项目 ID 自动取当前 projects/ 下最大编号 +1。写完即可交给
pipeline_master_run.py --project_id <id> --review-rounds 2 运行。
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from drama_factory.config import load_agnes_config
from drama_factory.workspace import Workspace


def next_project_id() -> int:
    ids = []
    for d in (ROOT / "projects").glob("*"):
        if d.is_dir() and re.fullmatch(r"\d+", d.name):
            ids.append(int(d.name))
    return max(ids, default=0) + 1


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    pack_path = Path(sys.argv[1])
    pack = json.loads(pack_path.read_text(encoding="utf-8"))

    pid = next_project_id()
    conf = load_agnes_config()
    ws = Workspace(conf["settings"], project_id=pid)

    project_fields = {
        "name": pack["name"],
        "type": pack.get("type", ""),
        "intro": pack.get("intro", ""),
        "art_style": pack.get("art_style", "2D_mature_urban_romance"),
        "story_style": pack.get("story_style", "Comedy_humor"),
        "video_ratio": pack.get("video_ratio", "9:16"),
        "image_model": pack.get("image_model", "agnes-image-2.5-flash"),
        "video_model": pack.get("video_model", "agnes-video-2.5-flash"),
        "video_mode": pack.get("video_mode", '["imageReference:3"]'),
    }
    ws.ensure_project(pid)
    ws.update_project(pid, **project_fields)
    print(f"项目 {pid} 已创建：《{pack['name']}》")

    if not ws.list_scripts(pid):
        ws.insert_scripts([{"name": pack.get("script_name", pack["name"]), "content": pack["script_content"]}])
        print("剧本已写入")

    asset_ids = {}
    for a in pack.get("assets", []):
        asset_data = {"name": a["name"], "type": a["type"], "describe": a["describe"]}
        if a.get("prompt"):
            asset_data["prompt"] = a["prompt"]
        aid = ws.insert_asset(asset_data, project_id=pid)
        asset_ids[a["name"]] = aid
        print(f"资产已写入: ID={aid} {a['name']} ({a['type']})")

    for shot in pack.get("shots", []):
        ids = [asset_ids[n] for n in shot.get("asset_names", []) if n in asset_ids]
        missing = [n for n in shot.get("asset_names", []) if n not in asset_ids]
        if missing:
            raise SystemExit(f"分镜引用了不存在的资产: {missing}")
        # video_desc 统一以「）」结尾、不带资产ID，这里自动追加 [关联资产ID]
        desc = shot["video_desc"].rstrip()
        if desc.endswith("）"):
            desc = desc[:-1].rstrip("，,、") + "、" + json.dumps(ids, ensure_ascii=False) + "）"
        sb_data = {
            "video_desc": desc,
            "track": shot["track"],
            "scene_id": shot["track"],
            "duration": float(shot["duration"]),
            "associate_assets_ids": json.dumps(ids),
            "should_generate_image": 1,
            "action_group": shot.get("action_group"),
        }
        if shot.get("prompt"):
            sb_data["prompt"] = shot["prompt"]
        sb_id = ws.insert_storyboard(pid, sb_data)
        print(f"分镜已写入: ID={sb_id} [{shot['track']}] {shot['duration']}s")

    print(f"项目 {pid} 初始化完成，共 {len(pack.get('shots', []))} 镜")
    print(f"下一步: python scripts/pipeline_master_run.py --project_id {pid} --review-rounds 2")


if __name__ == "__main__":
    main()
