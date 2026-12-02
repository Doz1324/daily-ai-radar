"""
状态管理与历史归档模块 (Git-as-State)
- 维护 seen_ids.json：精准过滤已推送文章（自动剥离公众号/UTM追踪参数），自动清理14天前旧记录防膨胀
- 维护 archive/YYYY-MM-DD.json 与 index.json：为静态简报网页提供零构建数据驱动支持
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# 需要剥离的常见追踪参数（尤其是微信公众号 chksm/scene 及通用 utm 参数）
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
        # 微信公众号永久链接核心参数是 __biz, mid, idx, sn，其余追踪参数剥离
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

    def save_daily_report(
        self,
        date_str: str,
        report: dict,
        site_cfg: dict,
        append_watch: bool = False,
    ) -> Path:
        """保存当日结构化简报 JSON，并自动更新 index.json 目录索引。"""
        out_path = self.archive_dir / f"{date_str}.json"

        if append_watch and out_path.exists():
            try:
                existing = json.loads(out_path.read_text(encoding="utf-8"))
                existing_alerts = existing.get("watch_alerts", [])
                new_items = report.get("sections", {}).get("competitions_and_baoyan", [])
                existing_alerts.extend(new_items)
                existing["watch_alerts"] = existing_alerts
                existing["updated_at"] = report.get("generated_at")
                report = existing
            except Exception:
                pass

        out_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        index_payload = self._rebuild_index(site_cfg)
        # 同步生成支持 file:// 双击直接打开 HTML 的内联数据包兜底文件
        if index_payload.get("latest") == date_str:
            bundle_js = (
                "window.__LATEST_RADAR_BUNDLE__ = "
                + json.dumps({"index": index_payload, "report": report}, ensure_ascii=False)
                + ";\n"
            )
            (self.data_dir / "latest_bundle.js").write_text(bundle_js, encoding="utf-8")
        return out_path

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
