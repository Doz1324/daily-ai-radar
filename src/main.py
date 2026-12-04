"""
Daily AI Radar 主控入口 (main.py)
核心可靠性保障：
  1. 支持双保险定时幂等 (--scheduled)：若首轮早报已成功推送 (daily_pushed=true)，备用定时秒退不重发；
  2. 同日重跑无损合并：保留当日早间已选出的全部条目，只追加新发现条目；
  3. 严格已读边界：只把实际送入大模型精读的 processed_ids 标为已读，超出批次上限的文章留待下次处理；
  4. 信源失败显式告警：竞赛官网等读取异常时如实记录并提醒“今日未能核对”。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SRC_DIR = Path(__file__).resolve().parent
ROOT_DIR = SRC_DIR.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from collectors import fetch_all_sources
from notifier import send_wechat_notification
from processor import build_empty_report, curate_with_llm
from state import StateManager


def load_dotenv_file(env_path: Path) -> None:
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def build_demo_report(date_str: str) -> dict:
    return {
        "date": date_str,
        "generated_at": datetime.now().astimezone().isoformat(),
        "daily_pushed": False,
        "provider": "demo",
        "headline": "高分辨率视触觉电子皮肤新架构发布；学术论文双栏保真翻译工具推荐",
        "editor_note": "今日重点推荐 1 篇薄型视触觉传感器论文与 1 款支持公式保真的开源论文翻译工具；数模官网已完成核对无新公告。",
        "source_status": {
            "total_checked": 6,
            "total_ok": 6,
            "failed_names": [],
            "competition_checked_ok": ["全国大学生数学建模竞赛官网"],
            "competition_failed": [],
        },
        "stats": {
            "raw_scanned": 42,
            "ai_filtered_noise": 14,
            "merged_duplicates": 6,
            "final_curated": 3,
        },
        "top_picks": [
            {
                "title": "薄型广角视触觉传感器新架构：指尖厚度压缩 45%",
                "tag": "视触觉传感器",
                "what": "用微透镜阵列结合侧向导光弹性体，将 GelSight 类指尖传感器厚度压至 9mm 内。",
                "why": "侧向混光结构与低成本硅胶工艺非常适合你们课题组做灵巧手指尖集成参考。",
                "url": "https://arxiv.org/list/cs.RO/recent",
                "source_name": "arXiv 触觉传感与反馈前沿",
            },
            {
                "title": "PDFMathTranslate 2.0：完整保留双栏排版与公式的开源论文翻译工具",
                "tag": "科研好工具",
                "what": "一键将英文 arXiv PDF 转为中英对照双栏排版，100% 保留数学公式与图表位置。",
                "why": "直接兼容你现有的免费/低价 API Key，精读机器人与传感器长文效率极高。",
                "url": "https://github.com/Byaidu/PDFMathTranslate",
                "source_name": "卡兹克 AIHOT 精选",
            },
        ],
        "sections": {
            "competitions_and_baoyan": [],
            "tools_and_ai": [
                {
                    "title": "PDFMathTranslate 2.0：完整保留双栏排版与公式的开源论文翻译工具",
                    "tag": "科研好工具",
                    "importance": 5,
                    "summary": "读 arXiv 触觉传感器论文时，传统网页翻译常把公式和双栏结构撞碎。该工具一键生成中英对照双栏 PDF。",
                    "highlights": [
                        "解决痛点：完整保留 LaTeX 数学公式、传感器结构图注与参考文献跳转",
                        "核心用法：`pip install pdf2zh` 后配置 API Key 即可命令行或本地拖拽翻译",
                    ],
                    "sources": [
                        {"name": "卡兹克 AIHOT 精选", "url": "https://github.com/Byaidu/PDFMathTranslate"}
                    ],
                }
            ],
            "tactile_research": [
                {
                    "title": "薄型广角视触觉传感器新架构：指尖厚度压缩 45%",
                    "tag": "视触觉传感器",
                    "importance": 5,
                    "summary": "提出微透镜阵列结合侧向导光弹性体结构，在不损失三维力场解耦精度下压缩体积，实现 60Hz 滑移检测。",
                    "highlights": [
                        "传感方案：微纳散射标记层 + 超薄广角成像模块",
                        "关键指标：法向力分辨率 0.02 N，厚度小于 9 mm",
                        "课题组启发：侧向均匀混光与硅胶浇筑方案易于实验室快速复现验证",
                    ],
                    "sources": [
                        {"name": "arXiv 触觉传感与反馈前沿", "url": "https://arxiv.org/list/cs.RO/recent"}
                    ],
                }
            ],
            "tech_news": [
                {
                    "title": "具身智能灵巧手供应链升温：柔性触觉阵列成硬件迭代焦点",
                    "tag": "具身智能硬件",
                    "importance": 4,
                    "summary": "多家机器人企业密集展示新一代高自由度灵巧手方案，行业焦点转向指尖与手掌全覆盖高耐用触觉阵列。",
                    "highlights": [
                        "核心事实：磁电式、压阻式与视触觉路线在精细装配场景加速落地",
                        "行业影响：利好触觉传感与力控反馈方向课题组的产学研需求",
                    ],
                    "sources": [{"name": "差评君", "url": "https://36kr.com"}],
                }
            ],
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily AI Radar - 个人科技与科研自动化情报站")
    parser.add_argument(
        "--mode",
        choices=["daily", "watch", "demo", "push-only"],
        default="daily",
        help="运行模式：daily(每日全量早报) | watch(白天重点竞赛巡检) | demo(生成演示数据) | push-only(推送今日已有归档)",
    )
    parser.add_argument(
        "--config",
        default=str(ROOT_DIR / "config.toml"),
        help="配置文件路径 (默认: config.toml)",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=None,
        help="覆盖回溯小时数",
    )
    parser.add_argument(
        "--scheduled",
        action="store_true",
        help="标记当前由定时任务触发：若今日早报已成功推送过，备用定时槽位直接幂等退出",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅生成网页数据与预览，不实际调用微信推送",
    )
    args = parser.parse_args()

    load_dotenv_file(ROOT_DIR / ".env")

    cfg_path = Path(args.config)
    with cfg_path.open("rb") as f:
        config = tomllib.load(f)

    site_cfg = config.get("site", {})
    tz_name = site_cfg.get("timezone", "Asia/Shanghai")
    now_local = datetime.now(ZoneInfo(tz_name))
    date_str = now_local.strftime("%Y-%m-%d")

    data_dir = ROOT_DIR / "web" / "data"
    state = StateManager(data_dir=data_dir, retention_days=14)

    if args.mode == "demo":
        print(f"[DEMO] 正在生成 {date_str} 演示简报与极简微信预览...")
        report = build_demo_report(date_str)
        out_path, merged = state.save_daily_report(date_str, report, site_cfg, merge_existing=False)
        send_wechat_notification(merged, preview_dir=data_dir, watch_mode=False, dry_run=True)
        print(f"[DONE] 演示数据已写入: {out_path}")
        return 0

    if args.mode == "push-only":
        existing = state.load_daily_report(date_str)
        if not existing:
            raise RuntimeError(f"未找到 {date_str} 的归档文件，请先运行 --mode daily")
        pushed = send_wechat_notification(existing, preview_dir=data_dir, watch_mode=False, dry_run=args.dry_run)
        if pushed:
            existing["daily_pushed"] = True
            state.save_daily_report(date_str, existing, site_cfg, merge_existing=False)
        return 0

    # 双保险定时幂等保护：首轮早报若已成功推过微信，后续备份 cron 直接秒退，绝不重发
    existing_today = state.load_daily_report(date_str)
    if args.scheduled and args.mode == "daily" and existing_today and existing_today.get("daily_pushed"):
        print(f"[SKIP] {date_str} 今日早报已在首轮定时成功推送过，备用定时槽位直接退出。")
        return 0

    watch_only = args.mode == "watch"
    mode_label = "重点巡检 (watch)" if watch_only else "每日早报 (daily)"
    print(f"[START] {date_str} 开始执行 {mode_label}...")

    items, fetch_stats = fetch_all_sources(
        config=config,
        state_is_seen_fn=state.is_seen,
        watch_only=watch_only,
        override_hours=args.hours,
    )
    overflow_count = max(0, len(items) - 60)
    print(
        f"[INFO] 采集汇总：共发现 {len(items)} 条未读候选内容"
        + (f"（本次将精读前 60 条，剩余 {overflow_count} 条保留未读状态留待下次处理）" if overflow_count else "。")
    )

    if not items:
        if watch_only:
            comp_failed = (fetch_stats.get("source_status") or {}).get("competition_failed") or []
            if comp_failed:
                print(f"[WARN] 重点巡检信源读取异常: {comp_failed}")
            else:
                print("[QUIET] 重点巡检无新增内容，保持静默不打扰。")
            return 0

        if existing_today and (existing_today.get("stats") or {}).get("final_curated", 0) > 0:
            # 当天早些时候已有精选内容，仅刷新最新信源核对状态，绝不冲掉已有卡片！
            existing_today["source_status"] = fetch_stats.get("source_status", {})
            existing_today["updated_at"] = now_local.isoformat()
            if not existing_today.get("daily_pushed"):
                pushed = send_wechat_notification(
                    existing_today, preview_dir=data_dir, watch_mode=False, dry_run=args.dry_run
                )
                existing_today["daily_pushed"] = pushed
            state.save_daily_report(date_str, existing_today, site_cfg, merge_existing=False)
            print(f"[INFO] {date_str} 无新增未读条目，已完整保留当日原有精选内容。")
            return 0

        empty_rep = build_empty_report(date_str, fetch_stats, watch_mode=False)
        pushed = send_wechat_notification(
            empty_rep, preview_dir=data_dir, watch_mode=False, dry_run=args.dry_run
        )
        empty_rep["daily_pushed"] = pushed
        state.save_daily_report(date_str, empty_rep, site_cfg, merge_existing=True)
        return 0

    report, processed_ids = curate_with_llm(
        items=items,
        config=config,
        date_str=date_str,
        fetch_stats=fetch_stats,
        watch_mode=watch_only,
    )

    curated_count = report.get("stats", {}).get("final_curated", 0)
    print(f"[AI] 本次精读完成：提炼出 {curated_count} 条新增精华（实际标记已读 {len(processed_ids)}/{len(items)} 条）。")

    # 严格只把实际送进模型精读过的 processed_ids 标为已读！
    state.mark_seen(processed_ids, now=now_local)
    state.save_seen(now=now_local)

    if watch_only and curated_count == 0:
        print("[QUIET] 新增内容经 AI 鉴别无高优竞赛/科研通知，不发送单推打扰。")
        return 0

    # 先与当日已有归档进行无损合并，再生成包含完整统计的微信卡片并保存
    _, merged_report = state.save_daily_report(
        date_str=date_str,
        report=report,
        site_cfg=site_cfg,
        merge_existing=True,
    )

    pushed = send_wechat_notification(
        report=merged_report,
        preview_dir=data_dir,
        watch_mode=watch_only,
        dry_run=args.dry_run,
    )
    if pushed and not watch_only:
        merged_report["daily_pushed"] = True
        out_path, _ = state.save_daily_report(
            date_str=date_str,
            report=merged_report,
            site_cfg=site_cfg,
            merge_existing=False,
        )
        print(f"[OK] 简报归档与推送状态已更新: {out_path}")
    else:
        print(f"[OK] 简报归档已保存: {data_dir / 'archive' / f'{date_str}.json'}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
