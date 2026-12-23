"""Drama Factory 漫剧标准工业化生成管线（导演台版主入口）：
采用「三视图定角色，单图做生成，人数做约束，必须使用汉字」方案，两段式批量编排：
1. 角色资产：生成标准三视图/四视图设定图（role，16:9）+ 自动派生单角色 Master Reference 单图（role_master，9:16/16:9）
2. 场景/道具资产：标准资产图（16:9 / 1:1），严格汉字招牌与环境
3. 分镜关键帧：严格使用 Master Reference + 场景参考图（不直接使用多视图），提示词注入 Exactly ONE character/人数硬约束，生成后调用 LLM 视觉检测人物数量与角色一致性，超额/不一致则自动重试/修复
4. 提示词阶段（prompts）：批量生成视频提示词 → validate_video_prompt 校验修正 → 落盘 projects/<pid>/video_prompts.json，支持人工审核/编辑与断点续跑（存在即跳过）
5. 视频生成（video）：从 video_prompts.json 读取已校验提示词，采用 agnes-video（按秒动作细分 + 无字幕负向约束 + 汉字约束）由首帧关键帧驱动生成 4-12s 视频，支持 --concurrency 并发
6. 全片组装（render）：通过 FFmpeg 无损标准化（竖屏 1080x1920，24fps）+ AAC 48kHz 立体声串联总片
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from drama_factory.config import load_agnes_config
from drama_factory.agnes import AgnesClient
from drama_factory.workspace import Workspace
from drama_factory.media import MediaPipeline


def log(msg: str):
    print(f"[pipeline] {msg}", flush=True)


def get_ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def run_pipeline(project_id: Optional[int] = None, stages: list[str] = None, concurrency: int = 1,
                 cameras: int = 1, chain: bool = True, review_rounds: int = 2,
                 image_provider: str = None, skip_checks: bool = False,
                 draft_mode: str = "auto"):
    if not project_id:
        raise SystemExit("请用 --project_id 指定项目（先由 scripts/daily_new_project.py 初始化）")
    if not stages:
        stages = ["assets", "storyboard", "prompts", "video", "render"]

    conf = load_agnes_config()

    # 生图渠道确认：命令行 --image-provider 优先，其次 agnes.config.json 的
    # drama_factory.image_provider，默认 agnes。key 单独存放在 image_providers.json
    from drama_factory.image_providers import list_providers
    active_provider = (image_provider or getattr(conf["settings"], "image_provider", "agnes") or "agnes").strip().lower()
    if active_provider not in list_providers():
        raise SystemExit(f"未知生图渠道: {active_provider}，可选: {', '.join(list_providers())}")
    conf["settings"].image_provider = active_provider
    src_tip = "命令行 --image-provider" if image_provider else (
        "agnes.config.json 配置" if getattr(conf["settings"], "image_provider", None) != "agnes" or active_provider != "agnes" else "默认值"
    )
    if active_provider != "agnes":
        log("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
        log(f"【生图渠道确认】本次生图使用外部渠道: {active_provider}（来源: {src_tip}）")
        log("所有关键帧/资产图将由该渠道生成；视频与文本仍走 Agnes。")
        log("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
    else:
        log(f"【生图渠道确认】本次生图使用默认渠道: agnes")

    ws = Workspace(conf["settings"], project_id=project_id)
    client = AgnesClient(conf)
    media = MediaPipeline(ws, client, conf["settings"], log=log)
    if skip_checks:
        # 对比模式：关闭逐帧质检（人物数量/拼版/乱码视觉检测），关键帧生成后直接进视频
        media.inspect_storyboard_character_count = lambda *a, **k: (True, [], False)
        review_rounds = 0
        log("【对比模式】--no-check 已启用：跳过逐帧质检与 2.5 整体审查，生成后不校验直接继续")
    project = ws.ensure_project()

    # 每个项目的资产与产出物统一存放在 projects/{pid}/（与项目内容文件同根）
    output_base = ROOT / "projects" / str(project_id)
    video_dir = output_base / "video"
    video_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_base / "video_manifest.json"
    prompts_path = output_base / "video_prompts.json"

    manifest: dict[int, str] = {}
    if manifest_path.exists():
        try:
            manifest = {int(k): v for k, v in json.loads(manifest_path.read_text(encoding="utf-8")).items()}
        except Exception as e:
            log(f"manifest 读取失败: {e}")

    prompts: dict[int, str] = {}
    if prompts_path.exists():
        try:
            prompts = {int(k): v for k, v in json.loads(prompts_path.read_text(encoding="utf-8")).items()}
        except Exception as e:
            log(f"video_prompts 读取失败: {e}")

    # ─────────────────────────────────────────────────────────────
    # 阶段 1：资产生成（三视图 + Master Reference 单图 + 场景/道具）
    # ─────────────────────────────────────────────────────────────
    if "assets" in stages:
        log("==================================================================")
        log("【阶段 1】资产提示词标准化 + 角色三视图与 Master Reference 单图生成")
        log("==================================================================")
        assets = ws.list_assets(project_id)

        for a in assets:
            aid = a["id"]
            name = a["name"]
            atype = a["type"]
            img_p = a["image_path"]
            master_p = a["master_image_path"]

            # 判断是否已存在有效资产图
            need_main = not (img_p and Path(img_p).exists() and Path(img_p).stat().st_size > 1000)
            need_master = (atype == "role") and not (master_p and Path(master_p).exists() and Path(master_p).stat().st_size > 1000)

            if not need_main and not need_master:
                log(f"资产 {aid}（{name}）已存在完整资产图，跳过")
                continue

            try:
                # 提示词校验与润色（幂等：已有定稿提示词则沿用，保证重跑/换渠道时提示词一致）
                if (a.get("prompt") or "").strip():
                    log(f"资产 {aid}（{name}）已有定稿提示词，跳过润色")
                else:
                    log(f"正在润色资产 {aid}（{name}，类型 {atype}）提示词…")
                    media.polish_asset_prompt(aid)

                # 生成资产图（角色为三视图/四视图设定图；角色会一并生成并绑定 master_image_path 单图）
                log(f"正在生成资产 {aid}（{name}）图像资产…")
                main_img = media.generate_asset_image(aid)
                log(f"资产 {aid}（{name}）生成成功: {main_img}")
                time.sleep(2)
            except Exception as e:
                log(f"资产 {aid}（{name}）生成异常: {e}")
                time.sleep(5)

    # ─────────────────────────────────────────────────────────────
    # 阶段 2：分镜图片提示词生成 + 分镜关键帧生成（主机位 + 多机位候选 + 动作衔接）
    # ─────────────────────────────────────────────────────────────
    if "storyboard" in stages:
        log("==================================================================")
        log(f"【阶段 2】分镜图片提示词 + 关键帧生成（Master Reference + 人数约束 + 多机位×{cameras} + 动作衔接）")
        log("==================================================================")
        sbs = ws.list_storyboards(project_id)

        # 2.0 图片提示词生成：分镜缺图片提示词时，由提示词 Agent 从分镜描述提炼
        #     单一时刻的纯中文构图描述并写回分镜记录（幂等：已有提示词则跳过）
        #     并发安全：workspace JSON 写入有 RLock 串行化；网络层退避重试在 client 内
        todo_img_prompts = [s["id"] for s in sbs if not (s.get("prompt") or "").strip()]

        def _gen_img_prompt(sid: int):
            try:
                media.generate_storyboard_image_prompt(sid)
            except Exception as e:
                log(f"分镜 {sid} 图片提示词生成失败: {e}")

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            list(as_completed([pool.submit(_gen_img_prompt, i) for i in todo_img_prompts]))

        # ── [导演台阶段] 白模预演：结构化布局（LLM 排版）→ PIL 渲染 → 0号位垫图 ──
        # draft_mode: auto = 布局 JSON + 程序渲染白模（可人工在导演台精修后重渲）；
        #             llm_image = 旧版 LLM 生图草图；off = 跳过导演台
        if draft_mode != "off":
            draft_tasks = []
            for s in sbs:
                sb_id = s["id"]
                draft_p = s.get("director_draft_path")
                img_p = s.get("image_path")
                # 如果主关键帧还没生成，且没有白模图，就先做白模预演
                if not (img_p and Path(img_p).exists() and Path(img_p).stat().st_size > 1000):
                    if not (draft_p and Path(draft_p).exists() and Path(draft_p).stat().st_size > 1000):
                        draft_tasks.append(sb_id)

            draft_ok: list[int] = []
            draft_fail: list[tuple[int, str]] = []

            def _gen_draft(sid: int):
                try:
                    log(f"正在生成分镜 {sid} 的导演台白模预演（{draft_mode}）...")
                    media.generate_director_layout_assets(sid, mode=draft_mode)
                    draft_ok.append(sid)
                except Exception as e:
                    draft_fail.append((sid, str(e)[:120]))
                    log(f"分镜 {sid} 导演台白模生成失败: {e}")

            if draft_tasks:
                log(f"--- [导演台阶段] 批量生成白模预演（{len(draft_tasks)} 镜，mode={draft_mode}） ---")
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    list(as_completed([pool.submit(_gen_draft, i) for i in draft_tasks]))
                # 白模失败绝不允许静默降级：失败镜将无 0号位垫图、走位权威块不注入，
                # 关键帧/视频提示词退化为纯 LLM 自由发挥（历史上曾因此漏检到成片才被目检打回）
                try:
                    _cur = ws.list_storyboards(project_id)
                    _have_draft = [s["id"] for s in _cur
                                   if s.get("director_draft_path")
                                   and Path(s["director_draft_path"]).exists()
                                   and Path(s["director_draft_path"]).stat().st_size > 1000]
                    _have_kf = [s["id"] for s in _cur
                                if s.get("image_path")
                                and Path(s["image_path"]).exists()
                                and Path(s["image_path"]).stat().st_size > 1000
                                and s["id"] not in _have_draft]
                    log("=" * 40)
                    log(f"【导演台参与率】白模垫图 {len(_have_draft)}/{len(_cur)} 镜"
                        f"（已有关键帧无需垫图 {len(_have_kf)} 镜；本次新生成 {len(draft_ok)} 镜）")
                    if draft_fail:
                        log(f"【导演台警告】{len(draft_fail)} 镜白模预演失败（无0号位垫图、无走位权威块，"
                            f"建议在 8902 导演台手工补布局后重跑该镜）: "
                            + "; ".join(f"分镜{sid}({msg[:60]})" for sid, msg in draft_fail))
                    log("=" * 40)
                except Exception as _stat_err:
                    log(f"导演台参与率统计失败: {_stat_err}")
        
        cam_pool = ["medium", "closeup", "wide", "over_shoulder", "low_angle", "high_angle"]

        # 关键帧任务清单：主机位 + 多机位候选（--cameras N），各分镜互相独立，可并发
        kf_tasks: list[tuple[int, Optional[str]]] = []
        for s in sbs:
            sb_id = s["id"]
            img_p = s["image_path"]
            if not (img_p and Path(img_p).exists() and Path(img_p).stat().st_size > 1000):
                kf_tasks.append((sb_id, None))
            else:
                log(f"分镜 {sb_id} 主机位关键帧已存在，跳过")
            if cameras > 1:
                # 导演台机位卡驱动的候选池：排除该镜主机位对应的机位（避免候选与主机位重复），
                # 其余按固定优先级取前 N-1 个
                def _pool_for(sid: int):
                    try:
                        primary = media.director_cam_hint(sid)
                    except Exception:
                        primary = None
                    if primary:
                        log(f"分镜 {sid} 主机位由导演台机位卡指定: {primary}（候选池已排除）")
                    return [a for a in cam_pool if a != primary]
                for angle in _pool_for(sb_id)[: cameras - 1]:
                    cam_file = output_base / "assets" / "storyboard" / f"{sb_id}_cam{angle}.jpg"
                    if not (cam_file.exists() and cam_file.stat().st_size > 1000):
                        kf_tasks.append((sb_id, angle))

        def _gen_keyframe(task: tuple[int, Optional[str]]):
            sb_id, angle = task
            if angle is None:
                for attempt in range(1, 3):
                    try:
                        log(f"正在生成分镜 {sb_id} 主机位关键帧（第 {attempt} 次尝试）…")
                        keyframe_path = media.generate_storyboard_image(sb_id)
                        log(f"分镜 {sb_id} 主机位关键帧完成: {keyframe_path}")
                        return
                    except Exception as e:
                        log(f"分镜 {sb_id} 关键帧生成失败: {e}")
                        time.sleep(4)
            else:
                try:
                    log(f"正在生成分镜 {sb_id} 候选机位 {angle}…")
                    media.generate_storyboard_image(sb_id, camera_angle=angle)
                except Exception as e:
                    log(f"分镜 {sb_id} 机位 {angle} 生成失败: {e}")

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            list(as_completed([pool.submit(_gen_keyframe, t) for t in kf_tasks]))

    # ── 阶段 2.5：关键帧整体审查（跨镜头）+ 针对性重生成闭环 ──
    if "storyboard" in stages and review_rounds > 0:
        all_ids = [s["id"] for s in sbs]
        for round_i in range(1, review_rounds + 1):
            log("------------------------------------------------------------------")
            log(f"【阶段 2.5】关键帧整体审查 第{round_i}/{review_rounds}轮（构图融合/角色一致性/字幕乱码）")
            log("------------------------------------------------------------------")
            verdicts = media.review_storyboards_batch(all_ids)
            if not verdicts:
                log("整体审查全部通过 ✅")
                break
            # 【全新质检规则】：取消每轮总数5张限制，改为每个分镜/关键帧独立允许重写重生成最多5次
            # 所有检出严重问题的分镜全部纳入重构，提示词Agent全量重写关键词
            to_fix = [sid for sid in sorted(verdicts.keys()) if media.qc_regen_allow_sb(sid)]
            skipped = [sid for sid in sorted(verdicts.keys()) if sid not in to_fix]
            log(f"整体审查严重问题 {len(verdicts)} 张，本轮全部打回重构重写关键词: {to_fix}"
                + (f"；达到单帧5次上限跳过: {skipped}" if skipped else ""))
            if not to_fix:
                log("所有问题分镜均已达单帧重试上限，终止整体审查")
                break

            def _fix_one(item: tuple[int, dict]):
                sb_id, v = item
                if not media.qc_regen_allow_sb(sb_id):
                    return
                media.qc_regen_consume_sb(sb_id, f"2.5整体审查分镜{sb_id}")
                try:
                    media.generate_storyboard_image(sb_id, fix_issues=v["issues"])
                except Exception as e:
                    log(f"分镜 {sb_id} 审查修正重生成失败: {e}")

            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                list(as_completed([pool.submit(_fix_one, (sid, verdicts[sid])) for sid in to_fix]))

    # ─────────────────────────────────────────────────────────────
    # 阶段 3：批量视频提示词生成 + 校验 + 落盘（人工可审核、断点续跑）
    # ─────────────────────────────────────────────────────────────
    if "prompts" in stages:
        log("==================================================================")
        log("【阶段 3】视频提示词批量生成与校验（落盘 video_prompts.json，支持人工审核）")
        log("==================================================================")
        sbs = ws.list_storyboards(project_id)
        failed_prompts: list[int] = []

        # 预检：过滤出确实需要生成提示词的分镜（幂等跳过 + 关键帧存在性检查）
        todo_prompts: list[dict] = []
        for s in sbs:
            sb_id = s["id"]
            if sb_id in prompts and prompts[sb_id].strip():
                log(f"分镜 {sb_id} 提示词已存在，跳过")
                continue
            img_p = s["image_path"]
            if not (img_p and Path(img_p).exists() and Path(img_p).stat().st_size > 1000):
                log(f"警告: 分镜 {sb_id} 关键帧缺失，跳过提示词生成（请先运行 storyboard 阶段）")
                continue
            todo_prompts.append(s)

        prompts_lock = threading.Lock()

        def _gen_one_prompt(s: dict) -> tuple[int, bool]:
            sb_id = s["id"]
            dur = float(s["duration"] or 5.0)
            try:
                asset_ids = json.loads(s["associate_assets_ids"] or "[]")
                track_items = [{"id": sb_id, "sources": "storyboard"}] + [
                    {"id": int(i), "sources": "assets"} for i in asset_ids
                ]

                # 生成 → 校验 Agent → 确定性机检闭环（不过自动带问题重试，仍不过抛错）
                v_prompt = media.generate_video_prompt_checked(track_items, dur)
                with prompts_lock:
                    prompts[sb_id] = v_prompt
                    prompts_path.write_text(json.dumps(prompts, ensure_ascii=False, indent=2), encoding="utf-8")
                log(f"分镜 {sb_id} 视频提示词已生成并校验落盘（时长 {int(max(4, min(12, round(dur))))}s）")
                return sb_id, True
            except Exception as e:
                log(f"分镜 {sb_id} 提示词生成失败: {e}")
                return sb_id, False

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            for fut in as_completed([pool.submit(_gen_one_prompt, s) for s in todo_prompts]):
                sb_id, ok = fut.result()
                if not ok:
                    failed_prompts.append(sb_id)

        log(f"提示词清单完成: {len(prompts)} 条已落盘 -> {prompts_path}")
        if failed_prompts:
            log("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")
            log(f"严重警告: {len(failed_prompts)} 条分镜提示词机检未通过: {failed_prompts}")
            log("这些分镜将在视频阶段被跳过！请处理后重跑 prompts 阶段补齐。")
            log("!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!")

    # ─────────────────────────────────────────────────────────────
    # 阶段 4：视频生成（链式：同动作组串行衔接 + 跨链并发 + 生成后抽末帧）
    # ─────────────────────────────────────────────────────────────
    if "video" in stages:
        log("==================================================================")
        log(f"【阶段 4】视频生成（agnes-video-2.5-flash + 链式动作衔接={chain} + 并发 {concurrency}）")
        log("==================================================================")
        sbs = ws.list_storyboards(project_id)

        # 幂等预检：过滤出需要生成视频的分镜
        pending: list[dict] = []
        for s in sbs:
            sb_id = s["id"]
            dur_clamped = int(max(4, min(12, round(float(s["duration"] or 5.0)))))
            final_clip_file = video_dir / f"sb_{sb_id:03d}_{dur_clamped}s.mp4"

            if sb_id in manifest and Path(manifest[sb_id]).exists() and Path(manifest[sb_id]).stat().st_size > 10000:
                # 已有视频但末帧缺失（动作组链需要）→ 补抽帧
                if chain and s["action_group"]:
                    nxt = ws.next_storyboard_in_group(sb_id)
                    if nxt and not (nxt["end_frame_path"] and Path(nxt["end_frame_path"]).exists()):
                        try:
                            media.extract_end_frame(sb_id, manifest[sb_id])
                        except Exception as e:
                            log(f"分镜 {sb_id} 补抽末帧失败: {e}")
                continue
            if final_clip_file.exists() and final_clip_file.stat().st_size > 10000:
                manifest[sb_id] = str(final_clip_file)
                manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                log(f"分镜 {sb_id} 视频文件已在磁盘，跳过")
                if chain and s["action_group"]:
                    nxt = ws.next_storyboard_in_group(sb_id)
                    if nxt and not (nxt["end_frame_path"] and Path(nxt["end_frame_path"]).exists()):
                        try:
                            media.extract_end_frame(sb_id, str(final_clip_file))
                        except Exception as e:
                            log(f"分镜 {sb_id} 补抽末帧失败: {e}")
                continue
            if sb_id not in prompts or not prompts[sb_id].strip():
                log(f"警告: 分镜 {sb_id} 无已校验提示词（video_prompts.json 缺失），跳过（请先运行 prompts 阶段）")
                continue
            pending.append(s)

        log(f"待生成分镜 {len(pending)} / {len(sbs)} 个")

        manifest_lock = threading.Lock()

        def _generate_one_video(s: dict, style_attempts: int = 1) -> tuple[int, bool, str]:
            sb_id = s["id"]
            dur = float(s["duration"] or 5.0)
            dur_clamped = int(max(4, min(12, round(dur))))
            final_clip_file = video_dir / f"sb_{sb_id:03d}_{dur_clamped}s.mp4"
            try:
                asset_ids = json.loads(s["associate_assets_ids"] or "[]")
                track_items = [{"id": sb_id, "sources": "storyboard"}] + [
                    {"id": int(i), "sources": "assets"} for i in asset_ids
                ]

                # 链式衔接：同动作组且有前置末帧 → generate_continuation_video（双图 keyframe 模式）
                # 否则常规单参考图模式；两者提示词均已在 prompts 阶段校验
                prev = ws.prev_storyboard_in_group(sb_id) if chain else None
                use_chain = False
                if prev:
                    prev_end = prev["end_frame_path"] if "end_frame_path" in prev.keys() else None
                    if prev_end and Path(prev_end).exists():
                        use_chain = True
                        saved_temp = media.generate_continuation_video(
                            prompts[sb_id], sb_id, track_items, dur, save_dir=str(video_dir)
                        )
                if not use_chain:
                    saved_temp = media.generate_video(
                        prompts[sb_id], track_items, dur,
                        save_dir=str(video_dir), skip_validation=True,
                    )
                saved_p = Path(saved_temp)
                if saved_p.resolve() != final_clip_file.resolve():
                    if final_clip_file.exists():
                        final_clip_file.unlink()
                    shutil.move(str(saved_p), str(final_clip_file))
                    saved_p = final_clip_file

                with manifest_lock:
                    manifest[sb_id] = str(saved_p)
                    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

                # 视频质量守卫：抽首/中/末三帧校验末帧漂移/分身/画风/服装一致性
                #（失败删除重生成，最多 2 轮）
                _role_refs = []
                for _aid in asset_ids:
                    try:
                        _a = ws.get_asset(int(_aid))
                    except Exception:
                        _a = None
                    if _a and _a.get("type") == "role":
                        _rp = (_a.get("master_image_path") or _a.get("image_path"))
                        if _rp and Path(_rp).exists():
                            _role_refs.append(_rp)
                style_ok, style_issues = media.check_video_style_guard(str(saved_p), ref_images=_role_refs)
                if not style_ok:
                    if style_attempts > 0:
                        log(f"【拦截】分镜 {sb_id} 视频风格跑偏（{style_issues[:80]}），"
                            f"将守卫质检信息同步给提示词 Agent 重写视频提示词并重生成（剩余重试 {style_attempts} 次）")
                        with manifest_lock:
                            manifest.pop(sb_id, None)
                            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                        try:
                            saved_p.unlink()
                        except OSError:
                            pass
                        # 将校验不通过的缺陷信息同步给视频提示词 Agent 重构提示词
                        try:
                            rewrite_hint = f"【视频质检拦截整改指令】：上一版视频被视觉守卫打回：{style_issues}。请重新优化动作分解与画面指令，严格保持 2D 动漫条漫插画风格，严禁克隆分身，动作幅度适度平稳，确保主体视觉稳定。"
                            new_vp = media.generate_video_prompt_checked(track_items, s["duration"])
                            new_vp = media._inject_into_section(new_vp, "[画面指令]", f"质检整改：{style_issues}。严禁分身与漂移。")
                            prompts[sb_id] = new_vp
                            prompts_path.write_text(json.dumps(prompts, ensure_ascii=False, indent=2), encoding="utf-8")
                            log(f"分镜 {sb_id} 视频提示词已由 Agent 针对守卫反馈重写完成")
                        except Exception as rewrite_e:
                            log(f"分镜 {sb_id} 视频提示词重写跳过: {rewrite_e}")
                        return _generate_one_video(s, style_attempts - 1)
                    log(f"【警告】分镜 {sb_id} 视频风格已校验重生成 1 次，按规则选择问题较小的当前版本放行: {style_issues[:80]}")

                log(f"分镜 {sb_id} 视频生成成功{'（链式衔接）' if use_chain else ''}: {saved_p.name}（{saved_p.stat().st_size/1024/1024:.2f} MB）")

                # 生成成功后立即抽末帧，供同动作组下一分镜衔接
                if chain and s["action_group"]:
                    try:
                        media.extract_end_frame(sb_id, str(saved_p))
                    except Exception as e:
                        log(f"分镜 {sb_id} 末帧抽取失败（下一分镜将退化为常规模式）: {e}")
                return sb_id, True, ""
            except Exception as e:
                log(f"分镜 {sb_id} 视频生成失败: {e}")
                return sb_id, False, str(e)

        # 编排：按 (action_group, id) 排序——同链严格串行（末帧依赖），无组分镜可并发
        def _orchestrate(rows: list):
            if concurrency <= 1 or not chain:
                ordered = sorted(rows, key=lambda r: (r["action_group"] or "", r["id"]))
                for s in ordered:
                    _generate_one_video(s)
                    time.sleep(5)
            else:
                # 跨链并发：无动作组的分镜 + 各动作组首镜头并发；组内后续等前驱完成
                from collections import defaultdict
                chains: dict[str, list[sqlite3.Row]] = defaultdict(list)
                free: list[sqlite3.Row] = []
                for s in rows:
                    if s["action_group"]:
                        chains[s["action_group"]].append(s)
                    else:
                        free.append(s)
                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    futures = [pool.submit(_generate_one_video, s) for s in free]
                    for chain_name, ch_rows in chains.items():
                        # 链内串行，链本身作为整体任务提交
                        def _run_chain(rows=ch_rows):
                            for s in sorted(rows, key=lambda r: r["id"]):
                                _generate_one_video(s)
                                time.sleep(5)
                        futures.append(pool.submit(_run_chain))
                    for f in as_completed(futures):
                        f.result()

        # 多轮自动补齐未完成分镜：持续重试直至全部分镜视频全部生成就绪，避免因限流/排队满漏镜后拼出残卷
        for round_idx in range(1, 31):
            missing = []
            for s in sbs:
                dur_clamped = int(max(4, min(12, round(float(s["duration"] or 5.0)))))
                final_clip_file = video_dir / f"sb_{s['id']:03d}_{dur_clamped}s.mp4"
                if not (final_clip_file.exists() and final_clip_file.stat().st_size > 10000):
                    if s["id"] in prompts and prompts[s["id"]].strip():
                        missing.append(s)
            if not missing:
                log(f"全部分镜视频（{len(sbs)} 镜）已全部生成就绪 ✅")
                break
            log(f"【阶段 4 轮次 {round_idx}】剩余 {len(missing)} / {len(sbs)} 镜未完成，自动重试补齐: {[m['id'] for m in missing]}")
            _orchestrate(missing)
            time.sleep(10)

        # 环节级一致性守卫：跨镜头对比角色服装/形象/画风（单镜守卫只看自己这一镜）
        for _round in range(1, 3):
            bad = media.review_videos_consistency(
                {int(k): v for k, v in manifest.items() if Path(v).exists()})
            if not bad:
                break
            log(f"【环节守卫】跨镜一致性检出不合格 {list(bad)}，删除后整轮重生成（第{_round}/2轮）")
            redo_rows = []
            for s in sbs:
                if s["id"] in bad:
                    v = manifest.pop(s["id"], None)
                    if v and Path(v).exists():
                        try:
                            Path(v).unlink()
                        except OSError:
                            pass
                    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                    redo_rows.append(s)
            if not redo_rows:
                break
            _orchestrate(redo_rows)

    # ─────────────────────────────────────────────────────────────
    # 阶段 5：FFmpeg 全片无损拼接与最终成片交付
    # ─────────────────────────────────────────────────────────────
    if "render" in stages:
        log("==================================================================")
        log("【阶段 5】全片标准化转码与立体声音频保留拼接")
        log("==================================================================")
        ffmpeg_exe = get_ffmpeg()
        sbs = ws.list_storyboards(project_id)

        norm_dir = output_base / "normalized"
        norm_dir.mkdir(parents=True, exist_ok=True)
        concat_list_file = norm_dir / "concat_list.txt"

        final_clips = []
        for sb in sbs:
            sb_id = sb["id"]
            if sb_id in manifest and Path(manifest[sb_id]).exists():
                final_clips.append((sb_id, Path(manifest[sb_id])))
            else:
                matches = list(video_dir.glob(f"sb_{sb_id:03d}_*.mp4"))
                if matches:
                    final_clips.append((sb_id, matches[0]))

        log(f"已收集到 {len(final_clips)} / {len(sbs)} 个分镜视频切片")
        if len(final_clips) < len(sbs):
            collected_ids = {c[0] for c in final_clips}
            missing_ids = [sb["id"] for sb in sbs if sb["id"] not in collected_ids]
            log(f"【拦截】仍有 {len(sbs) - len(final_clips)} 个分镜未完成视频生成（分镜 {missing_ids}），"
                f"拒绝拼接成片——不产出残缺版本。请补齐全部镜头后重跑 render 阶段。")
            sys.exit(1)

        # 按项目画幅选择标准化分辨率：9:16 竖屏 -> 1080x1920，其余 -> 1920x1080
        if (project.get("video_ratio") or "").strip().lower() == "9:16":
            norm_w, norm_h = 1080, 1920
        else:
            norm_w, norm_h = 1920, 1080

        with open(concat_list_file, "w", encoding="utf-8") as f:
            for sb_id, clip_path in final_clips:
                norm_file = norm_dir / f"norm_{sb_id}.mp4"
                log(f"正在标准化分镜 {sb_id}: {clip_path.name} -> {norm_w}x{norm_h} 24fps 48kHz AAC …")
                cmd = [
                    ffmpeg_exe, "-y",
                    "-i", str(clip_path.resolve()),
                    "-vf", f"scale={norm_w}:{norm_h}:force_original_aspect_ratio=decrease,pad={norm_w}:{norm_h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p",
                    "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-r", "24",
                    "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
                    str(norm_file.resolve())
                ]
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                f.write(f"file '{norm_file.resolve().as_posix()}'\n")

        final_movie = output_base / f"{project['name']}_完整成片.mp4"
        log(f"正在串联导出完整大电影: {final_movie.name} …")
        concat_cmd = [
            ffmpeg_exe, "-y",
            "-f", "concat", "-safe", "0",
            "-i", str(concat_list_file.resolve()),
            "-c", "copy",
            str(final_movie.resolve())
        ]
        subprocess.run(concat_cmd, check=True)
        log("==================================================================")
        log(f"影片制作完成！最终成片地址: {final_movie.resolve()}")
        log("==================================================================")

    # ─────────────────────────────────────────────────────────────
    # 阶段 6：字幕（whisper 语音时间轴 + 期望对白 → SRT/ASS → 烧录字幕版成片）
    # ─────────────────────────────────────────────────────────────
    if "subtitles" in stages:
        sbs_all = ws.list_storyboards(project_id)
        missing_sub = [s["id"] for s in sbs_all
                       if not (manifest.get(s["id"]) and Path(manifest[s["id"]]).exists())]
        if missing_sub:
            log(f"【拦截】分镜 {missing_sub} 缺少视频，跳过字幕烧录——不基于旧成片烧录字幕。")
        else:
            log("==================================================================")
            log("【阶段 6】字幕生成与烧录（whisper 时间轴 + 抖音风 ASS）")
            log("==================================================================")
            subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "gen_subtitles_drama_factory.py"),
                 "--project_id", str(project_id), "--burn"],
                cwd=ROOT, check=True,
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run Full Drama Pipeline")
    parser.add_argument("--project_id", type=int, default=None, help="项目 ID（由 scripts/daily_new_project.py 创建后获得）")
    parser.add_argument("--stage", "--stages", dest="stage", nargs="+",
                        default=["assets", "storyboard", "prompts", "video", "render", "subtitles"],
                        help="Stages to run: assets storyboard prompts video render subtitles")
    parser.add_argument("--concurrency", type=int, default=1,
                        help="并发数（默认 1 串行；>1 时关键帧/提示词/视频各阶段并发提交，注意 API 限流）")
    parser.add_argument("--cameras", type=int, default=1,
                        help="每个分镜生成的机位数（默认 1 仅主机位；>1 时额外生成机位候选图，成本增加）")
    parser.add_argument("--chain", action=argparse.BooleanOptionalAction, default=True,
                        help="动作链衔接（默认开启：同 action_group 的下一分镜以上一分镜末帧作首帧，画面无缝续接）")
    parser.add_argument("--review-rounds", type=int, default=2,
                        help="分镜关键帧整体审查轮数（默认 2；0 = 关闭整体审查。未通过的分镜将注入审查意见针对性重生成）")
    parser.add_argument("--image-provider", choices=["agnes", "gptimg", "aixoras"], default=None,
                        help="生图渠道（默认读 agnes.config.json 的 drama_factory.image_provider，再默认 agnes）；"
                             "外部渠道 key 单独存放在 image_providers.json")
    parser.add_argument("--no-check", action="store_true",
                        help="对比模式：跳过逐帧质检与 2.5 整体审查，关键帧生成后直接继续")
    parser.add_argument("--draft-mode", choices=["auto", "llm_image", "off"], default="auto",
                        help="导演台白模模式（默认 auto：LLM 结构化排版 + 程序渲染白模；"
                             "llm_image = 旧版 LLM 生图草图；off = 跳过白模预演）")
    args = parser.parse_args()
    run_pipeline(project_id=args.project_id, stages=args.stage, concurrency=max(1, args.concurrency),
                 cameras=max(1, args.cameras), chain=args.chain, review_rounds=max(0, args.review_rounds),
                 image_provider=args.image_provider, skip_checks=args.no_check,
                 draft_mode=args.draft_mode)
