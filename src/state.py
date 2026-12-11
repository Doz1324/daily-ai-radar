"""管理 45 天已读记录、同日双层归档与近 30 天精读索引。"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import mkstemp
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


def card_id(card: dict) -> str:
    first_url = next((src["url"] for src in card.get("sources", []) if src.get("url")), "")
    return card.get("id") or make_item_id(first_url, card.get("title", ""))


def push_status(report: dict) -> str:
    return report.get("push_status") or ("sent" if report.get("daily_pushed") else "none")


def _write_text(path: Path, content: str) -> None:
    fd, name = mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp:
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _write_json(path: Path, value: dict) -> None:
    _write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _instant(stamp: str) -> datetime:
    dt = datetime.fromisoformat(stamp)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _merge_sections(old: dict, new: dict) -> dict:
    # 一个新卡片可能同时引用两张旧卡。保留最早的卡片 ID，并收齐所有原文链接。
    groups: list[tuple[str, dict, set]] = []
    for sections in (old, new):
        for category in SECTION_KEYS:
            for original in sections.get(category) or []:
                card = dict(original, id=card_id(original))
                links = card.get("sources") or []
                keys = {("id", card["id"])}
                if card.get("title"):
                    keys.add(("title", card["title"].strip().casefold()))
                keys.update(("url", normalize_url(s["url"])) for s in links if s.get("url"))
                matches = [group for group in groups if keys & group[2]]
                if not matches:
                    groups.append((category, card, keys))
                    continue
                _, first, known_keys = matches[0]
                related = [group[1] for group in matches] + [card]
                sources = {}
                for entry in related:
                    for src in entry.get("sources") or []:
                        sources.setdefault((src.get("name"), normalize_url(src.get("url", ""))), src)
                first["sources"] = list(sources.values())
                first["highlights"] = list(dict.fromkeys(
                    point for entry in related for point in entry.get("highlights") or []
                ))
                known_keys.update(keys)
                for group in matches[1:]:
                    known_keys.update(group[2])
                    groups.remove(group)
    result = {key: [] for key in SECTION_KEYS}
    for category, card, _ in groups:
        result[category].append(card)
    return result


def merge_feed(old: list, new: list, sections: dict) -> list:
    feed = {}
    for entry in [*old, *new]:
        iid = entry.get("id") or make_item_id(entry.get("url", ""), entry["title"])
        item = feed.setdefault(iid, dict(entry, id=iid))
        names = [*(item.get("sources") or []), entry.get("source_name"), *(entry.get("sources") or [])]
        item["sources"] = list(dict.fromkeys(name for name in names if name))
        item["source_name"] = item.get("source_name") or next(iter(item["sources"]), "")
        for field in ("title", "url", "category", "published_at", "brief"):
            item[field] = item.get(field) or entry.get(field, "")
        first = item.get("first_seen_at") or ""
        other = entry.get("first_seen_at") or ""
        if other and other != first and (not first or _instant(other) < _instant(first)):
            first = other
        item["first_seen_at"] = first

    curated_urls = {normalize_url(src["url"]) for cards in sections.values() for card in cards
                    for src in card.get("sources") or [] if src.get("url")}
    for item in feed.values():
        item["curated"] = bool(item["url"] and normalize_url(item["url"]) in curated_urls)
    return list(feed.values())


def _merge_source_status(old: dict, new: dict) -> dict:
    if not new:
        return old
    status = dict(new)
    if new.get("details"):
        previous = (old.get("details") or []) if new.get("check_mode") == "watch" else []
        details = {s["id"]: s for s in [*previous, *new["details"]]}
        checks = list(details.values())
        status.update(
            details=checks, total_checked=len(checks), total_ok=sum(s["ok"] for s in checks),
            failed_names=[s["name"] for s in checks if not s["ok"]],
            competition_checked_ok=[s["name"] for s in checks if s.get("official_notice") and s["ok"]],
            competition_failed=[s["name"] for s in checks if s.get("official_notice") and not s["ok"]],
        )
    notices = {(n["source"], normalize_url(n["url"])): n for snapshot in (old, new)
               for n in snapshot.get("official_notices_found", [])}
    status["official_notices_found"] = list(notices.values())
    return status


class StateManager:
    def __init__(self, data_dir: Path, retention_days: int = 45) -> None:
        self.data_dir = data_dir
        self.archive_dir = data_dir / "archive"
        self.seen_path = data_dir / "seen_ids.json"
        self.index_path = data_dir / "index.json"
        self.retention_days = retention_days
        self.archive_dir.mkdir(parents=True, exist_ok=True)
        self.seen = json.loads(self.seen_path.read_text("utf-8")) if self.seen_path.exists() else {}
        self._prune_seen(datetime.now(timezone.utc))

    def _prune_seen(self, now: datetime) -> None:
        cutoff = now - timedelta(days=self.retention_days)
        for iid, ts in list(self.seen.items()):
            try:
                stamp = _instant(ts)
            except (TypeError, ValueError):
                self.seen[iid] = now.isoformat()
                continue
            if stamp < cutoff:
                del self.seen[iid]

    def is_seen(self, item_id: str) -> bool:
        return item_id in self.seen

    def mark_seen(self, item_ids: list[str], now: datetime | None = None) -> None:
        ts = (now or datetime.now(timezone.utc)).isoformat()
        for iid in item_ids:
            self.seen.setdefault(iid, ts)

    def save_seen(self, now: datetime | None = None) -> None:
        self._prune_seen(now or datetime.now(timezone.utc))
        _write_json(self.seen_path, self.seen)

    def load_daily_report(self, date_str: str) -> dict | None:
        path = self.archive_dir / f"{date_str}.json"
        return json.loads(path.read_text("utf-8")) if path.exists() else None

    def save_daily_report(
        self, date_str: str, report: dict, site_cfg: dict, merge_existing: bool = True,
        *, baseline: dict | None = None,
    ) -> tuple[Path, dict]:
        """两阶段写入可共用开跑前的 baseline，采集和模型统计各计一次。"""
        if baseline is None:
            baseline = (self.load_daily_report(date_str) or {}) if merge_existing else {}
        merged = self._merge_reports(baseline, report)
        path = self.archive_dir / f"{date_str}.json"
        _write_json(path, merged)
        index = self._rebuild_index(site_cfg)
        if index["latest"] == date_str:
            bundle = json.dumps({"index": index, "report": merged}, ensure_ascii=False)
            _write_text(self.data_dir / "latest_bundle.js", f"window.__LATEST_RADAR_BUNDLE__ = {bundle};\n")
        return path, merged

    def _merge_reports(self, existing: dict, incoming: dict) -> dict:
        sections = _merge_sections(existing.get("sections") or {}, incoming.get("sections") or {})
        merged = {**existing, **incoming, "sections": sections}
        merged["generated_at"] = existing.get("generated_at") or incoming.get("generated_at")
        merged["updated_at"] = incoming.get("updated_at") or incoming.get("generated_at")
        status = push_status(incoming)
        if status == "none" or push_status(existing) == "sent":
            status = push_status(existing)
        merged.update(push_status=status, daily_pushed=status == "sent")
        merged["source_status"] = _merge_source_status(
            existing.get("source_status") or {}, incoming.get("source_status") or {},
        )

        old_stats, new_stats = existing.get("stats") or {}, incoming.get("stats") or {}
        stats = {**old_stats, **new_stats}
        for key in ("raw_scanned", "ai_filtered_noise", "merged_duplicates", "prompt_tokens", "completion_tokens"):
            stats[key] = old_stats.get(key, 0) + new_stats.get(key, 0)
        stats["final_curated"] = sum(len(cards) for cards in sections.values())
        if "all_feed" in existing or "all_feed" in incoming:
            merged["all_feed"] = merge_feed(existing.get("all_feed", []), incoming.get("all_feed", []), sections)
            stats["all_feed_count"] = len(merged["all_feed"])
        merged["stats"] = stats

        picks = {}
        for pick in [*(incoming.get("top_picks") or []), *(existing.get("top_picks") or [])]:
            key = normalize_url(pick.get("url", "")) or pick.get("title")
            if key:
                picks.setdefault(key, pick)
        merged["top_picks"] = list(picks.values())[:3]
        had_content = existing.get("all_feed") or any((existing.get("sections") or {}).values())
        if had_content and incoming.get("provider") == "rule-only":
            for key in ("curation_status", "headline", "editor_note", "provider"):
                if key in existing:
                    merged[key] = existing[key]
        return merged

    def _rebuild_index(self, site_cfg: dict) -> dict:
        dates = sorted((p.stem for p in self.archive_dir.glob("????-??-??.json")), reverse=True)
        updated = datetime.now(timezone.utc).isoformat()
        index = {
            "latest": dates[0], "dates": dates, "updated_at": updated,
            "site": {"title": site_cfg.get("title", "个人 AI 与科研情报站"), "subtitle": site_cfg.get("subtitle", "")},
        }
        cutoff = (date.fromisoformat(dates[0]) - timedelta(days=29)).isoformat()
        items = {}
        for day in dates:
            if day < cutoff:
                break
            report = self.load_daily_report(day)
            for category, cards in (report.get("sections") or {}).items():
                for card in cards:
                    iid = card_id(card)
                    items.setdefault(iid, {
                        "id": iid, "date": day, "category": category, "tag": card.get("tag", ""),
                        "title": card["title"], "summary": card.get("summary", ""),
                        "sources": card.get("sources") or [], "importance": card.get("importance", 3),
                    })
        _write_json(self.data_dir / "search_index.json", {"updated_at": updated, "days": 30, "items": list(items.values())})
        _write_json(self.index_path, index)
        return index
