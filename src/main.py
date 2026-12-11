"""采集、双阶段归档与发布后的微信推送入口。"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SRC_DIR = Path(__file__).resolve().parent
ROOT_DIR = SRC_DIR.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import requests

from collectors import RawItem, fetch_all_sources
from notifier import UnconfirmedDelivery, send_wechat_notification
from processor import build_empty_report, curate_with_llm, degraded_report
from state import StateManager, card_id, push_status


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
    report = {
        "date": date_str,
        "generated_at": datetime.now().astimezone().isoformat(),
        "daily_pushed": False,
        "provider": "demo",
        "headline": "高分辨率视触觉电子皮肤新架构发布；学术论文双栏保真翻译工具推荐",
        "editor_note": "今日重点推荐 1 篇薄型视触觉传感器论文与 1 款支持公式保真的开源论文翻译工具。",
        "source_status": {
            "total_checked": 3,
            "total_ok": 3,
            "failed_names": [],
        },
        "stats": {
            "raw_scanned": 3,
            "ai_filtered_noise": 0,
            "merged_duplicates": 0,
            "final_curated": 3,
        },
        "top_picks": [
            {
                "title": "薄型广角视触觉传感器新架构：指尖厚度压缩 45%",
                "tag": "视触觉传感器",
                "what": "用微透镜阵列结合侧向导光弹性体，将 GelSight 类指尖传感器厚度压至 9mm 内。",
                "why": "侧向混光结构与低成本硅胶工艺非常适合你们课题组做灵巧手指尖集成参考。",
                "url": "https://arxiv.org/list/cs.RO/recent",
                "source_name": "arXiv 触觉传感与反馈",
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
                        {"name": "arXiv 触觉传感与反馈", "url": "https://arxiv.org/list/cs.RO/recent"}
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

    report["curation_status"] = "ready"
    report["all_feed"] = []
    for category, cards in report["sections"].items():
        for card in cards:
            source = card["sources"][0]
            item = RawItem(card_id(card), card["title"], source["url"], "demo", source["name"],
                           category, "", card["summary"], first_seen_at=report["generated_at"])
            report["all_feed"].append(item.feed_entry())
    return report


def _outputs(date_str: str, written: bool, notification: str = "none", watch_ids=()) -> None:
    path = os.getenv("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            print(f"archive_date={date_str}", f"archive_written={str(written).lower()}",
                  f"notification={notification}", f"watch_ids={json.dumps(list(watch_ids))}", sep="\n", file=f)


def _deliver(state, report, site_cfg, *, dry_run=False, watch_ids=None) -> int:
    day = report["date"]
    if watch_ids is not None:
        cards = [c for c in report["sections"]["competitions_and_baoyan"] if card_id(c) in watch_ids]
        if not cards and report.get("curation_status") != "degraded":
            return 0
        watch = {**report, "sections": {"competitions_and_baoyan": cards}}
        accepted = send_wechat_notification(watch, state.data_dir, watch_mode=True, dry_run=dry_run)
        return 0 if accepted or dry_run else 1

    if dry_run:
        send_wechat_notification(report, state.data_dir, dry_run=True)
        return 0
    if push_status(report) in {"pending", "sent"}:
        print(f"[SKIP] {day} 日报推送状态为 {push_status(report)}，跳过发送。")
        return 0

    def record(status: str) -> None:
        report.update(push_status=status, daily_pushed=(status == "sent"),
                      updated_at=datetime.now().astimezone().isoformat())
        state.save_daily_report(day, report, site_cfg, merge_existing=False)

    record("pending")
    if os.getenv("RADAR_DATA_WORKTREE"):
        # 工作流与本进程共用同一个数据分支工作树。推送失败会在微信请求前终止。
        try:
            subprocess.run(["bash", str(ROOT_DIR / ".github/scripts/persist-data.sh")], check=True)
        except (subprocess.CalledProcessError, OSError):
            record("failed")
            print("[ERROR] 日报推送锁持久化失败，微信请求尚未发出。")
            return 1
    try:
        accepted = send_wechat_notification(report, state.data_dir)
    except (requests.Timeout, UnconfirmedDelivery):
        print("[WARN] WxPusher 请求超时或受理回执不完整，保留 pending，请核对受理记录。")
        return 1
    except (requests.RequestException, ValueError, RuntimeError) as exc:
        print(f"[WARN] WxPusher 发送失败 ({type(exc).__name__})。")
        accepted = False
    record("sent" if accepted else "failed")
    return 0 if accepted else 1


def _run(args, state: StateManager, config: dict, now: datetime) -> int:
    site = config["site"]
    day = now.date().isoformat()
    if args.mode == "demo":
        path, report = state.save_daily_report(day, build_demo_report(day), site, merge_existing=False)
        send_wechat_notification(report, state.data_dir, dry_run=True)
        print(f"[DEMO] {path}")
        return 0

    notify_only = args.mode in {"notify-only", "push-only"}
    if notify_only:
        # 同一次工作流可能跨过北京时间午夜，始终读取刚刚通过线上校验的归档。
        day = os.getenv("RADAR_ARCHIVE_DATE") or day
        datetime.strptime(day, "%Y-%m-%d")
    previous = state.load_daily_report(day) or {}
    if notify_only:
        if args.no_notify:
            return 0
        if not previous:
            print(f"[ERROR] 找不到 {day} 的归档。")
            return 1
        watch_ids = os.getenv("RADAR_WATCH_IDS")
        return _deliver(state, previous, site, dry_run=args.dry_run,
                        watch_ids=json.loads(watch_ids) if watch_ids else None)

    watch = args.mode == "watch"
    if args.scheduled and not watch and push_status(previous) in {"sent", "pending"}:
        print(f"[SKIP] {day} 日报推送状态为 {push_status(previous)}，跳过定时采集。")
        _outputs(day, False)
        return 0

    known = {e["id"]: e for e in previous.get("all_feed", [])}
    observed, checks = fetch_all_sources(
        config, state.is_seen, watch_only=watch, override_hours=args.hours,
        today_sources={iid: entry["sources"] for iid, entry in known.items()},
    )
    candidates = [item for item in observed if item.id not in known]
    enriched = [item.feed_entry() for item in observed if item.id in known
                and set(item.sources).difference(known[item.id]["sources"])]
    if watch and not candidates and not enriched:
        print("[QUIET] 巡检无新增动态。")
        _outputs(day, False)
        return 0

    # 初始归档写完后进程可能中断。下一次日报可从已归档的摘要恢复尚未完成的精读。
    if not watch and previous.get("curation_status") == "pending":
        by_id = {item.id: item for item in observed}
        for iid, entry in known.items():
            if not state.is_seen(iid):
                candidates.append(by_id.get(iid) or RawItem(
                    iid, entry["title"], entry["url"], entry["source_name"], entry["source_name"],
                    entry["category"], entry["published_at"], entry["brief"], entry["sources"], entry["first_seen_at"],
                ))

    draft = build_empty_report(day, checks, watch)
    draft["all_feed"] = [it.feed_entry() for it in candidates] + enriched
    if candidates:
        note = "今日全网速览已更新，AI 精读生成中"
        draft.update(curation_status="pending", provider="collectors", headline=note, editor_note=note)
    _, report = state.save_daily_report(day, draft, site, baseline=previous)
    if candidates:
        try:
            curated, _ = curate_with_llm(candidates, config, day, checks, watch_mode=watch)
            curated["all_feed"].extend(enriched)
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            print(f"[WARN] 精读接口异常 ({type(exc).__name__})，发布速览归档。")
            curated = degraded_report(draft)
        _, report = state.save_daily_report(day, curated, site, baseline=previous)

    visible = [e["id"] for e in report["all_feed"]]
    state.mark_seen(visible, now)
    state.save_seen(now)
    print(f"[ARCHIVE] {day} 全网速览 {len(visible)} 条，精选 {report['stats']['final_curated']} 条。")

    watch_ids = None
    if watch:
        old_ids = {card_id(c) for c in (previous.get("sections") or {}).get("competitions_and_baoyan", [])}
        watch_ids = [card_id(c) for c in report["sections"]["competitions_and_baoyan"] if card_id(c) not in old_ids]
        notify = "watch" if watch_ids or (candidates and report["curation_status"] == "degraded") else "none"
    else:
        notify = "none" if push_status(report) in {"pending", "sent"} else "daily"
    _outputs(day, True, notify, watch_ids or [])
    if args.no_notify or notify == "none":
        return 0
    return _deliver(state, report, site, dry_run=args.dry_run, watch_ids=watch_ids)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Daily AI Radar")
    parser.add_argument("--mode", choices=["daily", "watch", "notify-only", "demo", "push-only"], default="daily")
    parser.add_argument("--config", default=str(ROOT_DIR / "config.toml"))
    parser.add_argument("--hours", type=int, help="覆盖采集回溯小时数")
    parser.add_argument("--scheduled", action="store_true", help="已发送或受理待核对的日报跳过定时采集")
    parser.add_argument("--no-notify", action="store_true", help="仅采集、精读与归档")
    parser.add_argument("--dry-run", action="store_true", help="生成归档与微信预览")
    args = parser.parse_args(argv)
    load_dotenv_file(ROOT_DIR / ".env")
    with Path(args.config).open("rb") as f:
        config = tomllib.load(f)
    now = datetime.now(ZoneInfo(config["site"].get("timezone", "Asia/Shanghai")))
    data_dir = ROOT_DIR / "web" / ("preview_data" if args.mode == "demo" else "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    # 目录锁也保护本机同时启动的 CLI，原子替换归档文件不会使锁失效。
    fd = os.open(data_dir, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return _run(args, StateManager(data_dir), config, now)
    finally:
        os.close(fd)


if __name__ == "__main__":
    raise SystemExit(main())
