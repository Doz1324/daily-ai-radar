"""
微信消息触达模块 (Notifier - WxPusher 极简一分钟卡片)
设计原则（微信与网页职责分离）：
  - 微信端：只放真实信源/竞赛核验状态 + 今日最值得看的 Top 3（每条仅两句：发生了什么 + 为什么值得点开），保证 30~60 秒读完；
  - 网页端：承载完整的论文创新点、工具具体用法、全部板块精选与收藏搜索。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import requests

WXPUSHER_API = "https://wxpusher.zjiecode.com/api/send/message"


def _competition_status_line(report: dict[str, Any]) -> str:
    src_status = report.get("source_status") or {}
    comp_failed = src_status.get("competition_failed") or []
    comp_ok = src_status.get("competition_checked_ok") or []
    comp_items = (report.get("sections") or {}).get("competitions_and_baoyan") or []

    if comp_failed:
        return f"🏆 **竞赛核验**：⚠️ 今日未能核对 `{'、'.join(comp_failed)}`（连接或解析异常，请留意）"
    if comp_items:
        return f"🏆 **竞赛核验**：🚨 发现 {len(comp_items)} 条新竞赛/保研相关动态（见下方或网页）"
    if comp_ok:
        return f"🏆 **竞赛核验**：✅ 已核对 `{'、'.join(comp_ok)}`，今日无新发布公告"
    return "🏆 **竞赛核验**：今日未启用竞赛监控源"


def build_daily_markdown(report: dict[str, Any], site_url: str = "") -> tuple[str, str]:
    """生成真正 1 分钟内可读完的极简早报微信卡片。"""
    date_str = report.get("date", "")
    short_date = date_str[5:] if len(date_str) >= 10 else date_str
    stats = report.get("stats") or {}
    src_status = report.get("source_status") or {}

    curated = int(stats.get("final_curated", 0))
    scanned = int(stats.get("raw_scanned", 0))
    filtered = int(stats.get("ai_filtered_noise", 0))
    total_ok = src_status.get("total_ok", 0)
    total_checked = src_status.get("total_checked", 0)
    failed_names = src_status.get("failed_names") or []

    if failed_names:
        card_summary = f"⚠️ {short_date} 早报｜精选{curated}条({len(failed_names)}源未核对)"[:45]
        health_str = f"⚠️ 信源核对 {total_ok}/{total_checked}（未核对：{'、'.join(failed_names)}）"
    else:
        card_summary = f"☀️ {short_date} 早报｜精选 {curated} 条（Top 3 速览）"[:45]
        health_str = f"✅ 信源核对 {total_ok}/{total_checked}" if total_checked else "✅ 本地演示"

    lines: list[str] = [
        f"## ☀️ {short_date} AI 与科研早报",
        f"{health_str} · 扫读 {scanned} 篇 · 过滤 {filtered} 条噪音",
        _competition_status_line(report),
        "",
    ]

    top_picks = (report.get("top_picks") or [])[:3]
    if top_picks:
        lines.append(f"### 🌟 今日最值得看的 {len(top_picks)} 条")
        for idx, pick in enumerate(top_picks, start=1):
            tag = pick.get("tag", "精选")
            title = pick.get("title", "")
            url = pick.get("url", "")
            what = pick.get("what", "")
            why = pick.get("why", "")
            title_md = f"[{title}]({url})" if url else title
            lines.append(f"**{idx}. [{tag}] {title_md}**")
            if what:
                lines.append(f"- 发生了什么：{what}")
            if why:
                lines.append(f"- 为什么值得看：{why}")
            lines.append("")
    else:
        lines.append(f"> {report.get('editor_note', '今日各信源暂无新增高价值内容。')}")
        lines.append("")

    secs = report.get("sections") or {}
    n_tac = len(secs.get("tactile_research") or [])
    n_ai = len(secs.get("tools_and_ai") or [])
    n_comp = len(secs.get("competitions_and_baoyan") or [])
    n_tech = len(secs.get("tech_news") or [])

    if site_url:
        full_link = f"{site_url.rstrip('/')}/?date={date_str}"
        lines.append("---")
        if curated > len(top_picks):
            lines.append(
                f"📑 今日共精选 **{curated} 条**（触觉传感 {n_tac} · 工具与AI {n_ai} · 竞赛 {n_comp} · 科技 {n_tech}），论文创新点与工具用法已归档至网页："
            )
        lines.append(f"👉 **[打开今日完整简报网页 ({short_date})]({full_link})**")

    return card_summary, "\n".join(lines)


def build_watch_markdown(report: dict[str, Any], site_url: str = "") -> tuple[str, str]:
    """生成白天竞赛/重点通知单独提醒消息。"""
    date_str = report.get("date", "")
    items = (report.get("sections") or {}).get("competitions_and_baoyan") or []
    first_title = items[0]["title"] if items else "重点竞赛与科研新动态"
    card_summary = f"🚨 重点提醒｜{first_title}"[:45]

    lines = ["## 🚨 竞赛与重点动态即时提醒", ""]
    for item in items:
        first_url = ((item.get("sources") or [{}])[0]).get("url", "")
        lines.append(f"### [{item.get('tag', '重点')}] {item['title']}")
        lines.append(item.get("summary", ""))
        for hl in item.get("highlights", []):
            lines.append(f"- {hl}")
        if first_url:
            lines.append(f"\n🔗 [查看官网公告原文]({first_url})")
        lines.append("")

    if site_url:
        lines.append(f"👉 [打开个人情报站]({site_url.rstrip('/')}/?date={date_str})")

    return card_summary, "\n".join(lines)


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
    resp.raise_for_status()
    res_json = resp.json()
    if res_json.get("code") != 1000:
        raise RuntimeError(f"WxPusher 返回异常: {res_json}")

    print(f"[OK] 微信推送成功！接收人数: {len(uids)}")
    return True
