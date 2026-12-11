"""生成每日微信速览或本轮巡检提醒，并读取 WxPusher 受理结果。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import requests

WXPUSHER_API = "https://wxpusher.zjiecode.com/api/send/message"


class UnconfirmedDelivery(RuntimeError):
    """请求可能已受理，缺少整批发送结果。"""


def build_daily_markdown(report: dict[str, Any], site_url: str = "") -> tuple[str, str]:
    date_str = report["date"]
    stats = report.get("stats") or {}
    status = report.get("source_status") or {}
    curated = stats.get("final_curated", 0)
    lines = [
        f"## {date_str[5:]} AI 与科研早报",
        f"信源在线 {status.get('total_ok', 0)}/{status.get('total_checked', 0)}",
    ]
    summary = f"{date_str[5:]} 早报｜精选 {curated} 条"
    if status.get("failed_names"):
        lines.append("未能读取：" + "、".join(status["failed_names"]))
    if report.get("curation_status") == "degraded":
        summary = "今日全网速览已更新，AI 精读暂缺"
        lines.extend(["", summary])
    else:
        for idx, pick in enumerate((report.get("top_picks") or [])[:3], 1):
            title = pick["title"]
            if pick.get("url"):
                title = f"[{title}]({pick['url']})"
            lines.extend(["", f"**{idx}. {title}**"])
            for key, label in (("what", "发生了什么"), ("why", "为什么值得看")):
                if pick.get(key):
                    lines.append(f"- {label}：{pick[key]}")
    counts = f"精选 {curated} 条"
    if "all_feed" in report:
        counts += f" · 全网速览 {len(report['all_feed'])} 条"
    lines.extend(["", counts])
    if site_url:
        lines.append(f"[打开今日日报]({site_url.rstrip('/')}/?date={date_str})")
    return summary[:45], "\n".join(lines)


def build_watch_markdown(report: dict[str, Any], site_url: str = "") -> tuple[str, str]:
    cards = report.get("sections", {}).get("competitions_and_baoyan", [])
    lines = ["## 竞赛与科研学习巡检"]
    summary = "竞赛与科研学习巡检"
    if report.get("curation_status") == "degraded":
        summary = "今日全网速览已更新，AI 精读暂缺"
        lines.append(summary)
    elif cards:
        summary = f"竞赛动态｜{cards[0]['title']}"
        for card in cards:
            url = next((s["url"] for s in card.get("sources", []) if s.get("url")), "")
            title = f"[{card['title']}]({url})" if url else card["title"]
            lines.extend(["", title, card.get("summary", "")])
    failed = (report.get("source_status") or {}).get("failed_names")
    if failed:
        lines.append("未能读取：" + "、".join(failed))
    if site_url:
        lines.append(f"[打开今日动态]({site_url.rstrip('/')}/?date={report['date']})")
    return summary[:45], "\n".join(lines)


def send_wechat_notification(
    report: dict[str, Any],
    preview_dir: Path,
    watch_mode: bool = False,
    dry_run: bool = False,
) -> bool:
    """发送 WxPusher 微信消息，并始终保存一份本地 Markdown 预览便于核对。"""
    site_url = os.getenv("SITE_BASE_URL", "").strip()
    date_str = report.get("date", "")

    if watch_mode:
        card_summary, md_body = build_watch_markdown(report, site_url)
    else:
        card_summary, md_body = build_daily_markdown(report, site_url)

    preview_path = preview_dir / "latest_wechat_preview.md"
    preview_path.write_text(f"<!-- Summary: {card_summary} -->\n\n{md_body}\n", encoding="utf-8")
    print(f"[INFO] 微信消息排版预览已生成: {preview_path}")

    app_token = os.getenv("WXPUSHER_APP_TOKEN", "").strip()
    uids_raw = os.getenv("WXPUSHER_UIDS", "").strip()
    uids = [u.strip() for u in uids_raw.split(",") if u.strip()]

    if dry_run or not app_token or not uids:
        reason = "--dry-run 模式" if dry_run else "未配置 WXPUSHER_APP_TOKEN / WXPUSHER_UIDS"
        print(f"[SKIP] 跳过真实微信发送 ({reason})。")
        return False

    jump_url = f"{site_url.rstrip('/')}/?date={date_str}" if site_url else ""
    payload: dict[str, Any] = {
        "appToken": app_token,
        "content": md_body,
        "summary": card_summary,
        "contentType": 3,
        "uids": uids,
        "verifyPayType": 0,
    }
    if jump_url:
        payload["url"] = jump_url

    resp = requests.post(WXPUSHER_API, json=payload, timeout=20)
    if resp.status_code in {408, 504}:
        raise requests.Timeout(f"HTTP {resp.status_code}")
    resp.raise_for_status()
    try:
        result = resp.json()
    except ValueError as exc:
        raise UnconfirmedDelivery("无法解析推送回执") from exc
    if not isinstance(result, dict) or "code" not in result:
        raise UnconfirmedDelivery("缺少推送回执状态")
    if result["code"] != 1000:
        raise RuntimeError(f"WxPusher 拒绝请求，状态码 {result['code']}")
    receipts = result.get("data")
    if isinstance(receipts, list) and receipts:
        codes = {row.get("code") for row in receipts if isinstance(row, dict)}
        if codes != {1000}:
            if 1000 in codes or None in codes or not codes:
                raise UnconfirmedDelivery("接收人回执不完整")
            raise RuntimeError("WxPusher 拒绝了所有接收人")

    print(f"[OK] 微信推送成功！接收人数: {len(uids)}")
    return True
