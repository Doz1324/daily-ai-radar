"""
多源异构信源采集层 (Collectors)
支持：
1. 标准 RSS / Atom (36氪、WeWe-RSS 微信公众号、RSSHub 等)
2. arXiv 学术论文接口 (针对【触觉传感与触觉反馈】课题组方向免登录直连)
3. Hacker News Algolia 高赞接口 (全球高信噪比 AI 工具与工程实践)
4. Jina Reader 网页提取 (AIhot 热门榜、数模/学科竞赛官网通知等)
5. X / Twitter 精选博主白名单接口 (Phase 3 接入 TwitterAPI.io)
"""

from __future__ import annotations

import email.utils
import html
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import quote_plus, urljoin, urlparse

import requests

from state import make_item_id, normalize_url

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 快速规则预筛：明显无价值的纯商业广告标题直接丢弃，省下大模型 Token
OBVIOUS_AD_PATTERNS = [
    re.compile(r"^(\[广告\]|【广告】|广告\s*\||推广\s*\||\[推广\])"),
    re.compile(r"(限时立减|扫码领课|保研岛.*训练营|夏令营.*报班|0元领.*资料包)"),
]


@dataclass
class RawItem:
    id: str
    title: str
    url: str
    source_id: str
    source_name: str
    category: str
    published_at: str
    summary: str

    def to_dict(self) -> dict:
        return asdict(self)


class _HTMLStripper(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data:
            self.parts.append(data)

    def get_text(self) -> str:
        raw = " ".join(self.parts)
        return re.sub(r"\s+", " ", html.unescape(raw)).strip()


def strip_html(raw_html: str, max_chars: int = 700) -> str:
    if not raw_html:
        return ""
    stripper = _HTMLStripper()
    try:
        stripper.feed(raw_html)
        text = stripper.get_text()
    except Exception:
        text = re.sub(r"<[^>]+>", " ", raw_html)
        text = re.sub(r"\s+", " ", html.unescape(text)).strip()
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "..."
    return text


def is_obvious_ad(title: str) -> bool:
    return any(pat.search(title or "") for pat in OBVIOUS_AD_PATTERNS)


def parse_flexible_date(date_str: str) -> datetime | None:
    if not date_str:
        return None
    date_str = date_str.strip()
    # RFC 2822 (RSS pubDate)
    try:
        dt = email.utils.parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    # ISO 8601 (Atom updated/published)
    try:
        iso_clean = date_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _child_text(elem: ET.Element, names: set[str]) -> str:
    for child in elem:
        if _local_tag(child.tag) in names and child.text:
            return child.text.strip()
    return ""


def _effective_cutoff(resp: requests.Response, hours: int) -> datetime:
    """优先依据目标服务器 HTTP Date 响应头计算时间窗口，彻底避免本地系统时间偏差导致误过滤。"""
    srv_date = parse_flexible_date(resp.headers.get("Date", ""))
    ref_now = srv_date or datetime.now(timezone.utc)
    return ref_now - timedelta(hours=hours)


def collect_rss(
    src: dict,
    hours: int,
    max_items: int,
    max_chars: int,
) -> tuple[list[RawItem], int]:
    """解析标准 RSS 2.0 或 Atom 订阅源（支持 36氪、WeWe-RSS 公众号等）。"""
    url = src.get("url", "").strip()
    if not url or "你的wewe-rss地址" in url:
        return [], 0

    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
    resp.raise_for_status()
    cutoff = _effective_cutoff(resp, hours)
    # 清理部分国内不规范 RSS 中未转义的裸 & 符号及非法控制字符
    xml_text = resp.content.decode(resp.apparent_encoding or "utf-8", errors="replace")
    xml_text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", xml_text)
    xml_text = re.sub(r"&(?!(?:[a-zA-Z]+|#\d+|#x[0-9a-fA-F]+);)", "&amp;", xml_text)
    root = ET.fromstring(xml_text.encode("utf-8"))

    entries: list[ET.Element] = []
    for elem in root.iter():
        if _local_tag(elem.tag) in {"item", "entry"}:
            entries.append(elem)

    items: list[RawItem] = []
    pre_filtered = 0

    for entry in entries:
        title = strip_html(_child_text(entry, {"title"}), max_chars=200)
        if not title:
            continue
        if is_obvious_ad(title):
            pre_filtered += 1
            continue

        # 提取链接 (RSS <link>文本 或 Atom <link href="..."/>)
        link = _child_text(entry, {"link"})
        if not link:
            for child in entry:
                if _local_tag(child.tag) == "link":
                    rel = child.attrib.get("rel", "alternate")
                    href = child.attrib.get("href", "").strip()
                    if href and rel in {"alternate", ""}:
                        link = href
                        break
        link = normalize_url(link)
        if not link:
            continue

        pub_raw = _child_text(entry, {"pubDate", "published", "updated", "date"})
        pub_dt = parse_flexible_date(pub_raw)
        if pub_dt and pub_dt < cutoff:
            continue

        body_raw = _child_text(entry, {"encoded", "content", "description", "summary"})
        summary = strip_html(body_raw, max_chars=max_chars)

        items.append(
            RawItem(
                id=make_item_id(link, title),
                title=title,
                url=link,
                source_id=src["id"],
                source_name=src["name"],
                category=src["category"],
                published_at=(pub_dt or datetime.now(timezone.utc)).isoformat(),
                summary=summary,
            )
        )
        if len(items) >= max_items:
            break

    return items, pre_filtered


def collect_arxiv(
    src: dict,
    hours: int,
    max_items: int,
    max_chars: int,
) -> tuple[list[RawItem], int]:
    """查询 arXiv 官方 API 获取触觉传感与反馈最新预印本论文。"""
    query = src.get("query", "").strip()
    if not query:
        return [], 0

    limit = int(src.get("max_items", min(max_items, 10)))
    api_url = (
        "http://export.arxiv.org/api/query?"
        f"search_query={quote_plus(query)}&sortBy=submittedDate&sortOrder=descending&max_results={limit * 2}"
    )
    # arXiv 官方 API 要求使用语义化科研脚本 User-Agent，伪装浏览器 UA 会被拦截返回 403
    arxiv_headers = {
        "User-Agent": "DailyAIRadar/1.0 (https://github.com/Doz1324/daily-ai-radar; tactile-robotics-reader)"
    }
    resp = requests.get(api_url, headers=arxiv_headers, timeout=25)
    if resp.status_code == 403:
        # 备选走 arXiv 官方机器人学 RSS 源筛选触觉/力控相关论文
        rss_resp = requests.get("https://rss.arxiv.org/rss/cs.RO", headers=arxiv_headers, timeout=25)
        rss_resp.raise_for_status()
        kw_re = re.compile(r"(tactile|haptic|visuotactile|skin|touch|force|dexterous|grasp)", re.I)
        rss_items, _ = collect_rss(
            {**src, "url": "https://rss.arxiv.org/rss/cs.RO"},
            hours=max(hours, 96),
            max_items=50,
            max_chars=max_chars,
        )
        matched = [it for it in rss_items if kw_re.search(it.title + " " + it.summary)]
        return (matched or rss_items)[:limit], 0
    resp.raise_for_status()
    root = ET.fromstring(resp.content)

    # arXiv 周末不更新，放宽时间窗至96小时以保证周一/周末有新论文可读（靠 seen_ids 防重复）
    arxiv_cutoff = _effective_cutoff(resp, max(hours, 96))

    items: list[RawItem] = []
    for entry in root:
        if _local_tag(entry.tag) != "entry":
            continue
        title = re.sub(r"\s+", " ", _child_text(entry, {"title"})).strip()
        link = _child_text(entry, {"id"}).strip()
        pub_dt = parse_flexible_date(_child_text(entry, {"published", "updated"}))
        if pub_dt and pub_dt < arxiv_cutoff:
            continue

        authors = [
            _child_text(child, {"name"})
            for child in entry
            if _local_tag(child.tag) == "author"
        ]
        author_str = ", ".join([a for a in authors if a][:4])
        if len(authors) > 4:
            author_str += " et al."

        abstract = strip_html(_child_text(entry, {"summary"}), max_chars=max_chars)
        summary = f"Authors: {author_str} | Abstract: {abstract}" if author_str else abstract

        items.append(
            RawItem(
                id=make_item_id(link, title),
                title=title,
                url=link,
                source_id=src["id"],
                source_name=src["name"],
                category=src["category"],
                published_at=(pub_dt or datetime.now(timezone.utc)).isoformat(),
                summary=summary,
            )
        )
        if len(items) >= limit:
            break

    return items, 0


def collect_hn_api(
    src: dict,
    hours: int,
    max_items: int,
    max_chars: int,
) -> tuple[list[RawItem], int]:
    """通过 Hacker News Algolia 官方接口抓取高赞 AI 工具与技术热帖。"""
    query = src.get("query", "AI OR LLM")
    min_points = int(src.get("min_points", 80))

    # 先获取一次轻量响应校准服务器时间，避免本机时钟偏移
    probe = requests.get(
        "https://hn.algolia.com/api/v1/search_by_date?tags=story&hitsPerPage=1",
        headers={"User-Agent": USER_AGENT},
        timeout=10,
    )
    probe.raise_for_status()
    cutoff_ts = int(_effective_cutoff(probe, hours).timestamp())

    url = (
        "https://hn.algolia.com/api/v1/search_by_date?"
        f"query={quote_plus(query)}&tags=story"
        f"&numericFilters=created_at_i>{cutoff_ts},points>{min_points}"
        f"&hitsPerPage={max_items}"
    )
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=15)
    resp.raise_for_status()
    hits = resp.json().get("hits", [])

    items: list[RawItem] = []
    for hit in hits:
        title = (hit.get("title") or "").strip()
        object_id = hit.get("objectID", "")
        hn_link = f"https://news.ycombinator.com/item?id={object_id}"
        target_url = normalize_url(hit.get("url") or hn_link)
        points = hit.get("points", 0)
        num_comments = hit.get("num_comments", 0)
        story_text = strip_html(hit.get("story_text") or "", max_chars=max_chars - 120)

        summary = f"HN 热度: {points} 赞 / {num_comments} 评论 | 讨论页: {hn_link}"
        if story_text:
            summary += f" | 摘要: {story_text}"

        items.append(
            RawItem(
                id=make_item_id(target_url, title),
                title=title,
                url=target_url,
                source_id=src["id"],
                source_name=src["name"],
                category=src["category"],
                published_at=hit.get("created_at") or datetime.now(timezone.utc).isoformat(),
                summary=summary,
            )
        )
    return items, 0


def collect_jina_web(
    src: dict,
    max_items: int,
    max_chars: int,
) -> tuple[list[RawItem], int]:
    """
    通过 Jina Reader (r.jina.ai) 或原生网页链接提取榜单/通知页条目（如 AIhot、数模竞赛官网）。
    """
    page_url = src.get("url", "").strip()
    if not page_url:
        return [], 0

    markdown_text = ""
    try:
        jina_url = f"https://r.jina.ai/{page_url}"
        resp = requests.get(
            jina_url,
            headers={"User-Agent": USER_AGENT, "X-Return-Format": "markdown"},
            timeout=25,
        )
        if resp.ok and len(resp.text) > 100:
            markdown_text = resp.text
    except Exception:
        markdown_text = ""

    extracted_links: list[tuple[str, str, str]] = []
    if markdown_text:
        # 提取 Markdown 中的标题链接 [Title](https://...) 及其附近上下文
        for match in re.finditer(r"\[([^\[\]\n]{8,140})\]\((https?://[^\s\)]+)\)", markdown_text):
            title = re.sub(r"\s+", " ", match.group(1)).strip()
            link = normalize_url(match.group(2))
            start = max(0, match.start() - 40)
            end = min(len(markdown_text), match.end() + 200)
            ctx = re.sub(r"\s+", " ", markdown_text[start:end]).strip()
            extracted_links.append((title, link, ctx[:max_chars]))
    else:
        # 降级：直接抓取原始 HTML 提取 <a href="...">Title</a>
        resp = requests.get(page_url, headers={"User-Agent": USER_AGENT}, timeout=20)
        resp.encoding = resp.apparent_encoding or "utf-8"
        for match in re.finditer(
            r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
            resp.text,
            flags=re.IGNORECASE | re.DOTALL,
        ):
            href = urljoin(page_url, match.group(1).strip())
            title = strip_html(match.group(2), max_chars=140)
            if len(title) >= 8 and href.startswith("http"):
                extracted_links.append((title, normalize_url(href), title))

    seen_local: set[str] = set()
    items: list[RawItem] = []
    pre_filtered = 0

    ignore_words = {"登录", "注册", "关于我们", "隐私政策", "联系我们", "首页", "ICP备", "备案"}

    for title, link, ctx in extracted_links:
        if any(w in title for w in ignore_words):
            continue
        if is_obvious_ad(title):
            pre_filtered += 1
            continue
        parsed = urlparse(link)
        if parsed.path in {"", "/"} and parsed.netloc == urlparse(page_url).netloc:
            continue

        iid = make_item_id(link, title)
        if iid in seen_local:
            continue
        seen_local.add(iid)

        items.append(
            RawItem(
                id=iid,
                title=title,
                url=link,
                source_id=src["id"],
                source_name=src["name"],
                category=src["category"],
                published_at=datetime.now(timezone.utc).isoformat(),
                summary=ctx,
            )
        )
        if len(items) >= max_items:
            break

    return items, pre_filtered


def collect_twitter_api(
    src: dict,
    cutoff: datetime,
    max_items: int,
    max_chars: int,
) -> tuple[list[RawItem], int]:
    """
    Phase 3：通过 TwitterAPI.io 拉取白名单博主的原创干货推文（隔离 For You 推荐算法与主号风险）。
    """
    api_key = os.getenv("TWITTER_API_IO_KEY", "").strip()
    accounts = src.get("accounts", [])
    if not api_key or not accounts:
        return [], 0

    from_clause = " OR ".join([f"from:{acct.lstrip('@')}" for acct in accounts])
    query = f"({from_clause}) -is:retweet -is:reply"

    resp = requests.get(
        "https://api.twitterapi.io/twitter/tweet/advanced_search",
        params={"query": query, "queryType": "Latest"},
        headers={"X-API-Key": api_key, "User-Agent": USER_AGENT},
        timeout=20,
    )
    resp.raise_for_status()
    tweets = resp.json().get("tweets", [])

    items: list[RawItem] = []
    for tw in tweets:
        text = (tw.get("text") or "").strip()
        if len(text) < 25:
            continue
        author = (tw.get("author") or {}).get("userName", "unknown")
        tweet_id = tw.get("id", "")
        url = tw.get("url") or f"https://x.com/{author}/status/{tweet_id}"
        pub_dt = parse_flexible_date(tw.get("createdAt", ""))
        if pub_dt and pub_dt < cutoff:
            continue

        first_line = text.splitlines()[0][:90]
        title = f"@{author}: {first_line}"
        items.append(
            RawItem(
                id=make_item_id(url, title),
                title=title,
                url=url,
                source_id=src["id"],
                source_name=f"X (@{author})",
                category=src["category"],
                published_at=(pub_dt or datetime.now(timezone.utc)).isoformat(),
                summary=text[:max_chars],
            )
        )
        if len(items) >= max_items:
            break

    return items, 0


def fetch_all_sources(
    config: dict,
    state_is_seen_fn,
    watch_only: bool = False,
    override_hours: int | None = None,
) -> tuple[list[RawItem], dict]:
    """遍历启用的信源抓取未读内容，单源失败自动隔离不影响整体。"""
    site_cfg = config.get("site", {})
    llm_cfg = config.get("llm", {})

    hours = override_hours or (
        site_cfg.get("watch_lookback_hours", 6)
        if watch_only
        else site_cfg.get("lookback_hours", 28)
    )
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    default_max_items = int(site_cfg.get("max_items_per_source", 15))
    max_chars = int(llm_cfg.get("max_input_chars_per_item", 700))

    collected: list[RawItem] = []
    seen_in_batch: set[str] = set()
    stats = {
        "sources_checked": 0,
        "sources_failed": [],
        "raw_fetched": 0,
        "skipped_seen": 0,
        "pre_filtered_ads": 0,
    }

    for src in config.get("sources", []):
        if not src.get("enabled", True):
            continue
        if watch_only and not src.get("watch", False):
            continue

        stats["sources_checked"] += 1
        stype = src.get("type", "rss")
        max_items = int(src.get("max_items", default_max_items))

        try:
            if stype == "rss":
                batch, ads = collect_rss(src, hours, max_items, max_chars)
            elif stype == "arxiv":
                batch, ads = collect_arxiv(src, hours, max_items, max_chars)
            elif stype == "hn_api":
                batch, ads = collect_hn_api(src, hours, max_items, max_chars)
            elif stype == "jina_web":
                batch, ads = collect_jina_web(src, max_items, max_chars)
            elif stype == "twitter_api":
                batch, ads = collect_twitter_api(src, cutoff, max_items, max_chars)
            else:
                print(f"[WARN] 未知信源类型 {stype}: {src.get('name')}")
                continue

            stats["pre_filtered_ads"] += ads
            stats["raw_fetched"] += len(batch)

            new_from_src = 0
            for item in batch:
                if item.id in seen_in_batch or state_is_seen_fn(item.id):
                    stats["skipped_seen"] += 1
                    continue
                seen_in_batch.add(item.id)
                collected.append(item)
                new_from_src += 1

            print(f"[OK] {src['name']}: 抓到 {len(batch)} 条 (新增未读 {new_from_src} 条)")
        except Exception as exc:
            print(f"[WARN] 信源抓取失败 [{src.get('name')}]: {exc}")
            stats["sources_failed"].append({"name": src.get("name", ""), "error": str(exc)})

    return collected, stats
