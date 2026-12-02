"""
微信消息触达模块 (Notifier - WxPusher 零封号方案)
支持：
1. 每日 1 分钟极简早报卡片（含降噪统计 + 各板块 Top 精华 + 底部一键跳转个人简报网页）
2. 白天竞赛/重点动态单推提醒
3. 本地未配 Token 时自动生成 Markdown 预览文件，零报错可调试
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import requests

WXPUSHER_API = "https://wxpusher.zjiecode.com/api/send/message"

SECTION_META = [
    ("competitions_and_baoyan", "🏆 竞赛与保研干货", 3),
    ("tools_and_ai", "🛠️ 好工具与 AI 实操", 4),
    ("tactile_research", "🦾 触觉传感与反馈前沿", 3),
    ("tech_news", "🌐 科技与数码大事", 4),
]


def build_daily_markdown(report: dict[str, Any], site_url: str = "") -> tuple[str, str]:
    """生成适合手机微信 1 分钟扫读的精简早报 Markdown 及卡片标题摘要。"""
    date_str = report.get("date", "")
    short_date = date_str[5:] if len(date_str) >= 10 else date_str
    stats = report.get("stats", {})
    curated = stats.get("final_curated", 0)
    filtered = stats.get("ai_filtered_noise", 0)
    saved_min = stats.get("estimated_saved_minutes", 15)

    # WxPusher 要求 summary 控制在较短长度以在微信列表完美显示
    card_summary = f"☀️ {short_date} 早报｜精选{curated}条·拦截{filtered}条噪音"[:45]

    lines: list[str] = [
        f"## ☀️ {date_str} AI 与科研早报",
        f"> 🛡️ **已替你扫读 {stats.get('raw_scanned', 0)} 篇 · 拦截 {filtered} 条软广噪音 · 约省 {saved_min} 分钟**",
        "",
        f"**💡 主编导读**：{report.get('editor_note', '')}",
        "",
    ]

    sections = report.get("sections", {})
    for sec_key, sec_title, max_preview in SECTION_META:
        items = sections.get(sec_key, [])
        if not items:
            if sec_key == "competitions_and_baoyan":
                lines.append(f"### {sec_title}")
                lines.append("- *今日无新增重要竞赛通知（已自动过滤营销软文）*")
                lines.append("")
            continue

        lines.append(f"### {sec_title}（共 {len(items)} 条）")
        # 按重要度排序取前 max_preview 条展示在微信卡片内
        sorted_items = sorted(items, key=lambda x: x.get("importance", 3), reverse=True)
        for item in sorted_items[:max_preview]:
            stars = "🔥" if item.get("importance", 3) >= 5 else "▪️"
            tag = item.get("tag", "")
            title = item.get("title", "")
            summary = item.get("summary", "")
            first_url = ((item.get("sources") or [{}])[0]).get("url", "")
            title_part = f"[{title}]({first_url})" if first_url else title
            lines.append(f"- {stars} **[{tag}] {title_part}**")
            if summary:
                lines.append(f"  {summary}")

        if len(items) > max_preview:
            lines.append(f"- *…其余 {len(items) - max_preview} 条请点下方完整网页查看*")
        lines.append("")

    if site_url:
        full_link = f"{site_url.rstrip('/')}/?date={date_str}"
        lines.append("---")
        lines.append(f"👉 **[点击打开今日完整互动简报页（支持分类筛选与收藏）]({full_link})**")

    return card_summary, "\n".join(lines)


def build_watch_markdown(report: dict[str, Any], site_url: str = "") -> tuple[str, str]:
    """生成白天竞赛/重点通知单独提醒消息。"""
    date_str = report.get("date", "")
    items = report.get("sections", {}).get("competitions_and_baoyan", [])
    first_title = items[0]["title"] if items else "重点竞赛与科研新动态"
    card_summary = f"🚨 重点提醒｜{first_title}"[:45]

    lines = [
        "## 🚨 竞赛与重点动态即时提醒",
        "",
    ]
    for item in items:
        first_url = ((item.get("sources") or [{}])[0]).get("url", "")
        lines.append(f"### [{item.get('tag', '重点')}] {item['title']}")
        lines.append(item.get("summary", ""))
        for hl in item.get("highlights", []):
            lines.append(f"- {hl}")
        if first_url:
            lines.append(f"\n🔗 [查看原文通知]({first_url})")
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
        "contentType": 3,  # 3 = Markdown 渲染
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
