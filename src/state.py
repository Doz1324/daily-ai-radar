"""
状态管理与历史归档模块 (Git-as-State)
- 维护 seen_ids.json：精准过滤已交给模型处理过的文章（剥离公众号/UTM追踪参数），自动清理14天前旧记录
- 同日重跑增量合并：同一天多次运行时保留当日已选出的全部卡片，仅追加新条目，绝不覆盖丢失早间内容
- 维护 archive/YYYY-MM-DD.json 与 index.json：为静态简报网页提供数据驱动支持
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

SECTION_KEYS = [
    "competitions_and_baoyan",
    "tools_and_ai",
    "tactile_research",
    "tech_news",
]

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "chksm",
    "scene",
    "subscene",
    "clicktime",
    "enterid",
    "from",
    "isappinstalled",
    "spm",
}


def normalize_url(url: str) -> str:
    """规范化 URL，去除无意义的动态追踪参数，避免同一篇文章被重复推送。"""
    url = (url or "").strip()
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        filtered_query = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if k.lower() not in TRACKING_PARAMS
        ]
        filtered_query.sort()
        cleaned = parsed._replace(
            query=urlencode(filtered_query),
            fragment="",
        )
        return urlunparse(cleaned)
    except Exception:
        return url


def make_item_id(url: str, title: str = "") -> str:
    """生成稳定的 16 位文章指纹 ID。"""
    norm = normalize_url(url)
    raw_key = norm if norm else title.strip().lower()
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:16]


def _card_dedup_keys(card: dict) -> set[str]:
    """提取卡片的所有规范化 URL 与标题指纹，用于同日重跑去重合并。"""
    keys: set[str] = set()
    title = (card.get("title") or "").strip().lower()
    if title:
        keys.add(f"title:{title}")
    for src in card.get("sources") or []:
        u = normalize_url(src.get("url", ""))
        if u:
            keys.add(f"url:{u}")
    return keys


class StateManager:
    def __init__(self, data_dir: Path, retention_days: int = 14) -> None:
        self.data_dir = data_dir
        self.archive_dir = data_dir / "archive"
        self.seen_path = data_dir / "seen_ids.json"
        self.index_path = data_dir / "index.json"
        self.retention_days = retention_days

        self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.seen: dict[str, str] = self._load_seen()

    def _load_seen(self) -> dict[str, str]:
        if not self.seen_path.exists():
            return {}
        try:
            data = json.loads(self.seen_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
        except Exception:
            pass
        return {}

    def is_seen(self, item_id: str) -> bool:
        return item_id in self.seen

    def mark_seen(self, item_ids: list[str], now: datetime | None = None) -> None:
        ts = (now or datetime.now(timezone.utc)).isoformat()
        for iid in item_ids:
            if iid:
                self.seen[iid] = ts

    def save_seen(self, now: datetime | None = None) -> None:
        ref = now or datetime.now(timezone.utc)
        cutoff = ref - timedelta(days=self.retention_days)
        pruned: dict[str, str] = {}
        for iid, ts_str in self.seen.items():
            try:
                dt = datetime.fromisoformat(ts_str)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                if dt >= cutoff:
                    pruned[iid] = ts_str
            except Exception:
                pruned[iid] = ref.isoformat()

        self.seen = pruned
        self.seen_path.write_text(
            json.dumps(pruned, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def load_daily_report(self, date_str: str) -> dict | None:
        path = self.archive_dir / f"{date_str}.json"
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None

    def save_daily_report(
        self,
        date_str: str,
        report: dict,
        site_cfg: dict,
        merge_existing: bool = True,
    ) -> tuple[Path, dict]:
        """
        保存当日结构化简报 JSON。
        若 merge_existing=True 且当日已有归档，则保留早间已选出的全部条目并追加新增条目，绝不覆盖冲掉旧内容。
        """
        out_path = self.archive_dir / f"{date_str}.json"
        existing = self.load_daily_report(date_str) if merge_existing else None

        if existing and existing.get("sections"):
            report = self._merge_reports(existing, report)

        out_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        index_payload = self._rebuild_index(site_cfg)
        if index_payload.get("latest") == date_str:
            bundle_js = (
                "window.__LATEST_RADAR_BUNDLE__ = "
                + json.dumps({"index": index_payload, "report": report}, ensure_ascii=False)
                + ";\n"
            )
            (self.data_dir / "latest_bundle.js").write_text(bundle_js, encoding="utf-8")
        return out_path, report

    def _merge_reports(self, existing: dict, incoming: dict) -> dict:
        """将同日新跑出的条目无损追加进当日已有简报中。"""
        merged_sections: dict[str, list[dict]] = {}
        total_curated = 0

        old_secs = existing.get("sections") or {}
        new_secs = incoming.get("sections") or {}

        for sec_key in SECTION_KEYS:
            old_cards = list(old_secs.get(sec_key) or [])
            seen_keys: set[str] = set()
            for c in old_cards:
                seen_keys.update(_card_dedup_keys(c))

            for c in new_secs.get(sec_key) or []:
                ckeys = _card_dedup_keys(c)
                if ckeys and (ckeys & seen_keys):
                    continue
                old_cards.append(c)
                seen_keys.update(ckeys)

            merged_sections[sec_key] = old_cards
            total_curated += len(old_cards)

        # 合并 top_picks（优先保留最新高优或去重凑满3条）
        merged_picks: list[dict] = []
        seen_pick_urls: set[str] = set()
        for pick in list(incoming.get("top_picks") or []) + list(existing.get("top_picks") or []):
            u = normalize_url(pick.get("url", "")) or pick.get("title", "")
            if not u or u in seen_pick_urls:
                continue
            seen_pick_urls.add(u)
            merged_picks.append(pick)
            if len(merged_picks) >= 3:
                break

        old_stats = existing.get("stats") or {}
        new_stats = incoming.get("stats") or {}

        # 若原有归档已有实质标题，优先保留早间主标题（除非原归档为空）
        old_curated_count = sum(len(old_secs.get(k) or []) for k in SECTION_KEYS)
        headline = (
            existing.get("headline")
            if old_curated_count > 0 and existing.get("headline")
            else incoming.get("headline", "")
        )
        editor_note = (
            existing.get("editor_note")
            if old_curated_count > 0 and existing.get("editor_note")
            else incoming.get("editor_note", "")
        )

        return {
            "date": existing.get("date") or incoming.get("date"),
            "generated_at": existing.get("generated_at") or incoming.get("generated_at"),
            "updated_at": incoming.get("generated_at"),
            "daily_pushed": bool(existing.get("daily_pushed") or incoming.get("daily_pushed")),
            "provider": incoming.get("provider") or existing.get("provider", ""),
            "headline": headline,
            "editor_note": editor_note,
            "source_status": incoming.get("source_status") or existing.get("source_status", {}),
            "stats": {
                "raw_scanned": int(old_stats.get("raw_scanned", 0))
                + int(new_stats.get("raw_scanned", 0)),
                "ai_filtered_noise": int(old_stats.get("ai_filtered_noise", 0))
                + int(new_stats.get("ai_filtered_noise", 0)),
                "merged_duplicates": int(old_stats.get("merged_duplicates", 0))
                + int(new_stats.get("merged_duplicates", 0)),
                "final_curated": total_curated,
                "prompt_tokens": int(old_stats.get("prompt_tokens", 0))
                + int(new_stats.get("prompt_tokens", 0)),
                "completion_tokens": int(old_stats.get("completion_tokens", 0))
                + int(new_stats.get("completion_tokens", 0)),
            },
            "top_picks": merged_picks,
            "sections": merged_sections,
        }

    def _rebuild_index(self, site_cfg: dict) -> dict:
        dates = sorted(
            [
                p.stem
                for p in self.archive_dir.glob("*.json")
                if len(p.stem) == 10 and p.stem[4] == "-"
            ],
            reverse=True,
        )
        index_payload = {
            "latest": dates[0] if dates else "",
            "dates": dates,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "site": {
                "title": site_cfg.get("title", "个人 AI 与科研情报站"),
                "subtitle": site_cfg.get("subtitle", ""),
            },
        }
        self.index_path.write_text(
            json.dumps(index_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return index_payload
