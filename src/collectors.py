"""
多源异构信源采集层 (Collectors)
支持：
1. 标准 RSS / Atom (卡兹克 AIHOT 精选、差评 RSS、公众号 RSS 等)
2. 全国数模官网公告专用采集器 (mcm_notice：直接读官方公告列表并点进内页核对发布时间、正文与附件)
3. arXiv 学术论文接口 (针对【触觉传感与触觉反馈】课题组方向免登录直连)
4. Hacker News Algolia 首页与关键词接口、Hugging Face 每日论文
5. Jina Reader 网页提取 (自动剔除图片/静态资源，防误抓无关链接)
6. X / Twitter 精选博主白名单接口
"""

from __future__ import annotations

import email.utils
import html
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import quote_plus, urljoin, urlparse
from zoneinfo import ZoneInfo

import requests

from state import make_item_id, normalize_url

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

STATIC_ASSET_EXTS = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".bmp",
    ".css",
    ".js",
    ".woff",
    ".woff2",
    ".ttf",
    ".mp4",
    ".mp3",
)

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
    sources: list[str] = field(default_factory=list)
    first_seen_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def __post_init__(self) -> None:
        self.sources = list(dict.fromkeys([self.source_name, *self.sources]))

    def feed_entry(self) -> dict:
        return {
            "id": self.id, "title": self.title, "url": self.url,
            "sources": self.sources.copy(), "source_name": self.source_name,
            "category": self.category, "published_at": self.published_at,
            "first_seen_at": self.first_seen_at,
            "brief": strip_html(self.summary or self.title, 120)[:120], "curated": False,
        }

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
    cleaned_html = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    stripper = _HTMLStripper()
    try:
        stripper.feed(cleaned_html)
        text = stripper.get_text()
    except Exception:
        text = re.sub(r"<[^>]+>", " ", cleaned_html)
        text = re.sub(r"\s+", " ", html.unescape(text)).strip()
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "..."
    return text


def is_obvious_ad(title: str) -> bool:
    return any(pat.search(title or "") for pat in OBVIOUS_AD_PATTERNS)


def is_static_asset_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    return path.endswith(STATIC_ASSET_EXTS)


def parse_flexible_date(date_str: str) -> datetime | None:
    if not date_str:
        return None
    date_str = date_str.strip()
    try:
        dt = email.utils.parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        iso_clean = date_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _effective_cutoff(resp: requests.Response, hours: int) -> datetime:
    """优先依据目标服务器 HTTP Date 响应头计算时间窗口，避免本机时钟偏差导致误过滤。"""
    srv_date = parse_flexible_date(resp.headers.get("Date", ""))
    ref_now = srv_date or datetime.now(timezone.utc)
    return ref_now - timedelta(hours=hours)


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _child_text(elem: ET.Element, names: set[str]) -> str:
    for child in elem:
        if _local_tag(child.tag) in names and child.text:
            return child.text.strip()
    return ""


def collect_rss(
    src: dict,
    hours: int,
    max_items: int,
    max_chars: int,
) -> tuple[list[RawItem], int]:
    """解析标准 RSS 2.0 或 Atom 订阅源（支持 AIHOT 精选、差评 RSS、公众号 RSS 等）。"""
    url = src.get("url", "").strip()
    if not url or "你的wewe-rss地址" in url or "你的订阅地址" in url:
        return [], 0

    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=25)
    resp.raise_for_status()
    cutoff = _effective_cutoff(resp, hours)

    xml_text = resp.content.decode(resp.apparent_encoding or "utf-8", errors="replace")
    xml_text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", xml_text)
    xml_text = re.sub(r"&(?!(?:[a-zA-Z]+|#\d+|#x[0-9a-fA-F]+);)", "&amp;", xml_text)
    root = ET.fromstring(xml_text.encode("utf-8"))

    entries: list[ET.Element] = [
        elem for elem in root.iter() if _local_tag(elem.tag) in {"item", "entry"}
    ]

    items: list[RawItem] = []
    pre_filtered = 0

    for entry in entries:
        title = strip_html(_child_text(entry, {"title"}), max_chars=200)
        if not title:
            continue
        if is_obvious_ad(title):
            pre_filtered += 1
            continue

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
        if not link or is_static_asset_url(link):
            continue

        pub_raw = _child_text(entry, {"pubDate", "published", "updated", "date"})
        pub_dt = parse_flexible_date(pub_raw)
        if pub_dt and pub_dt < cutoff:
            continue

        # 优先取精简 description/summary，若为空再取全文 encoded/content，防止长文头部寒暄占满摘要
        desc_raw = _child_text(entry, {"description", "summary"})
        full_raw = _child_text(entry, {"encoded", "content"})
        body_raw = desc_raw if len(strip_html(desc_raw, 120)) >= 30 else (full_raw or desc_raw)
        summary = strip_html(body_raw, max_chars=max_chars)

        items.append(
            RawItem(
                id=make_item_id(link, title),
                title=title,
                url=link,
                source_id=src["id"],
                source_name=src["name"],
                category=src["category"],
                published_at=pub_dt.isoformat() if pub_dt else "",
                summary=summary,
            )
        )
        if len(items) >= max_items:
            break

    return items, pre_filtered


def collect_mcm_notice(
    src: dict,
    hours: int,
    max_items: int,
    max_chars: int,
    state_is_seen_fn,
) -> tuple[list[RawItem], int]:
    """
    全国大学生数学建模竞赛官网专用采集器：
    1. 直接解析官网首页真实的公告节点链接 (/html_cn/node/*.html)，绝不混入图片或导航栏；
    2. 列表结构无法识别时，记录该信源解析失败；
    3. 对未读公告点进详情页，核对真实发布时间（精确到分钟）、正文适用对象、截止日期与附件名。
    """
    base_url = src.get("url", "https://www.mcm.edu.cn/").strip()
    resp = requests.get(base_url, headers={"User-Agent": USER_AGENT}, timeout=20)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding or "utf-8"
    cutoff = _effective_cutoff(resp, hours)

    notice_candidates: list[tuple[str, str]] = []
    seen_urls: set[str] = set()
    for match in re.finditer(
        r'href=["\']([^"\']*html_cn/node/[a-f0-9]+\.html)["\'][^>]*>(.*?)</a>',
        resp.text,
        flags=re.I | re.S,
    ):
        full_url = normalize_url(urljoin(base_url, match.group(1).strip()))
        title = strip_html(match.group(2), max_chars=160)
        if not title or full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        notice_candidates.append((title, full_url))

    if not notice_candidates:
        raise RuntimeError("数模官网未解析到 /html_cn/node/ 公告列表，页面结构异常")

    shanghai_tz = ZoneInfo("Asia/Shanghai")
    items: list[RawItem] = []

    # 检查前 6 条最新公告，已读过的直接跳过不重复请求详情页
    for list_title, detail_url in notice_candidates[:6]:
        iid = make_item_id(detail_url, list_title)
        if state_is_seen_fn(iid):
            continue

        detail_resp = requests.get(detail_url, headers={"User-Agent": USER_AGENT}, timeout=15)
        detail_resp.raise_for_status()
        detail_resp.encoding = detail_resp.apparent_encoding or "utf-8"
        plain = strip_html(detail_resp.text, max_chars=4000)

        # 提取内页精确发布时间（如 "2026-12-01 08:09"）
        dt_match = re.search(r"(20\d{2}-\d{2}-\d{2})\s+(\d{2}:\d{2})", plain)
        pub_dt: datetime | None = None
        pub_label = "未知日期"
        if dt_match:
            pub_label = f"{dt_match.group(1)} {dt_match.group(2)}"
            try:
                local_dt = datetime.strptime(pub_label, "%Y-%m-%d %H:%M").replace(tzinfo=shanghai_tz)
                pub_dt = local_dt.astimezone(timezone.utc)
            except Exception:
                pub_dt = None

        # 严格核对发布时间是否在监控时间窗口内
        if pub_dt and pub_dt < cutoff:
            continue

        # 截取正文核心区（从发布时间之后到“前一篇:”或“相关文章”之前）
        body_slice = plain
        if dt_match:
            body_slice = plain[dt_match.end() :]
        for stop_marker in ("前一篇:", "前一篇：", "相关文章"):
            pos = body_slice.find(stop_marker)
            if pos != -1:
                body_slice = body_slice[:pos]
        body_slice = body_slice.strip()

        summary = f"官网公告发布时间: {pub_label} | 公告详情: {body_slice}"[:max_chars]
        items.append(
            RawItem(
                id=iid,
                title=list_title,
                url=detail_url,
                source_id=src["id"],
                source_name=src["name"],
                category=src["category"],
                published_at=pub_dt.isoformat() if pub_dt else "",
                summary=summary,
            )
        )
        if len(items) >= max_items:
            break

    return items, 0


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
        "https://export.arxiv.org/api/query?"
        f"search_query={quote_plus(query)}&sortBy=submittedDate&sortOrder=descending&max_results={limit * 2}"
    )
    arxiv_headers = {
        "User-Agent": "DailyAIRadar/1.0 (https://github.com/Doz1324/daily-ai-radar; tactile-robotics-reader)"
    }
    resp = requests.get(api_url, headers=arxiv_headers, timeout=25)
    if resp.status_code in {403, 429} or resp.status_code >= 500:
        kw_re = re.compile(r"(tactile|haptic|skin|touch|force|dexterous|grasp|piezoresistive|soft actuator|teleoperation)", re.I)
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
    arxiv_cutoff = _effective_cutoff(resp, max(hours, 96))

    items: list[RawItem] = []
    for entry in root:
        if _local_tag(entry.tag) != "entry":
            continue
        title = re.sub(r"\s+", " ", _child_text(entry, {"title"})).strip()
        link = normalize_url(_child_text(entry, {"id"}).strip())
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
                published_at=pub_dt.isoformat() if pub_dt else "",
                summary=summary,
            )
        )
        if len(items) >= limit:
            break

    return items, 0


def collect_hf_papers(
    src: dict, hours: int, max_items: int, max_chars: int,
) -> tuple[list[RawItem], int]:
    resp = requests.get(src["url"], headers={"User-Agent": USER_AGENT}, timeout=25)
    resp.raise_for_status()
    cutoff = _effective_cutoff(resp, hours)
    items = []
    for entry in resp.json():
        paper = entry.get("paper") or {}
        paper_id = paper.get("id")
        title = strip_html(paper.get("title", ""), 200)
        if not paper_id or not title:
            continue
        published = parse_flexible_date(entry.get("publishedAt") or paper.get("publishedAt", ""))
        if published and published < cutoff:
            continue
        url = f"https://huggingface.co/papers/{paper_id}"
        items.append(RawItem(
            id=make_item_id(url), title=title, url=url, source_id=src["id"],
            source_name=src["name"], category=src["category"],
            published_at=published.isoformat() if published else "",
            summary=strip_html(paper.get("summary", ""), max_chars),
        ))
        if len(items) >= max_items:
            break
    return items, 0


def collect_hn_api(
    src: dict,
    hours: int,
    max_items: int,
    max_chars: int,
) -> tuple[list[RawItem], int]:
    """首页榜单按积分筛选，关键词订阅沿用时间窗口。"""
    min_points = int(src.get("min_points", 60))
    if src.get("mode") == "front_page":
        url = f"https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage={max_items}"
    else:
        probe = requests.get(
            "https://hn.algolia.com/api/v1/search_by_date?tags=story&hitsPerPage=1",
            headers={"User-Agent": USER_AGENT}, timeout=10,
        )
        probe.raise_for_status()
        cutoff_ts = int(_effective_cutoff(probe, hours).timestamp())
        url = (
            "https://hn.algolia.com/api/v1/search_by_date?"
            f"query={quote_plus(src.get('query', 'AI'))}&tags=story"
            f"&numericFilters=created_at_i>{cutoff_ts},points>={min_points}&hitsPerPage={max_items}"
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
        if is_static_asset_url(target_url):
            continue
        points = hit.get("points") or 0
        if points < min_points or not title:
            continue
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
                published_at=hit.get("created_at") or "",
                summary=summary,
            )
        )
    return items, 0


def collect_jina_web(
    src: dict,
    max_items: int,
    max_chars: int,
) -> tuple[list[RawItem], int]:
    """通过 Jina Reader 或原生网页提取资讯条目（严格剔除图片、样式表等静态资源链接）。"""
    page_url = src.get("url", "").strip()
    if not page_url:
        return [], 0

    pattern = re.compile(src["url_pattern"]) if src.get("url_pattern") else None
    best_titles: dict[str, str] = {}
    ads = 0

    def keep_link(href: str, label: str) -> None:
        nonlocal ads
        link = normalize_url(urljoin(page_url, html.unescape(href)))
        if not link.startswith(("https://", "http://")) or is_static_asset_url(link):
            return
        if pattern and not pattern.match(link):
            return
        if urlparse(link).path in {"", "/"} and urlparse(link).netloc == urlparse(page_url).netloc:
            return
        title = re.sub(r"\s+", " ", label).strip(" #*\t\n")
        if not title or (not pattern and len(title) < 8) or title.lower().startswith("image "):
            return
        if title in {"登录", "注册", "关于我们", "隐私政策", "联系我们", "首页", "备案"}:
            return
        if is_obvious_ad(title):
            ads += 1
            return
        if len(title) > len(best_titles.get(link, "")):
            best_titles[link] = title

    try:
        reader = requests.get(
            f"https://r.jina.ai/{page_url}",
            headers={"User-Agent": USER_AGENT, "X-Return-Format": "markdown"}, timeout=25,
        )
        reader.raise_for_status()
        # 移除缩略图后，再取外层文章链接中的标题；纯图片链接没有标题。
        markdown = re.sub(r"!\[[^\]]*\]\([^\s)]+\)", "", reader.text)
        for match in re.finditer(r'\[((?:[^\[\]]|\[[^\[\]]*\])+)\]\(([^\s)]+)(?:\s+"[^"]*")?\)', markdown):
            keep_link(match[2], match[1])
    except requests.RequestException:
        pass

    if not best_titles:
        resp = requests.get(page_url, headers={"User-Agent": USER_AGENT}, timeout=20)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or "utf-8"
        for match in re.finditer(
            r"""<a\b[^>]*?\bhref=["']([^"']+)["'][^>]*>(.*?)</a>""",
            resp.text, flags=re.I | re.S,
        ):
            keep_link(match[1], strip_html(match[2], max_chars))

    items = []
    for url, label in best_titles.items():
        items.append(RawItem(
            id=make_item_id(url), title=label[:200], url=url, source_id=src["id"],
            source_name=src["name"], category=src["category"], published_at="",
            summary=label[:max_chars],
        ))
        if len(items) >= max_items:
            break
    return items, ads


def collect_twitter_api(
    src: dict,
    cutoff: datetime,
    max_items: int,
    max_chars: int,
) -> tuple[list[RawItem], int]:
    """拉取白名单博主的原创推文，每轮只请求一页。"""
    blipbird_key = os.getenv("BLIPBIRD_API_KEY", "").strip()
    api_key = blipbird_key or os.getenv("TWITTER_API_IO_KEY", "").strip()
    host = "api.blipbird.com" if blipbird_key else "api.twitterapi.io"
    accounts = src.get("accounts", [])
    if not api_key or not accounts:
        return [], 0

    from_clause = " OR ".join([f"from:{acct.lstrip('@')}" for acct in accounts])
    query = f"({from_clause}) -is:retweet -is:reply"

    resp = requests.get(
        f"https://{host}/twitter/tweet/advanced_search",
        params={"query": query, "queryType": "Latest"},
        headers={"X-API-Key": api_key, "User-Agent": USER_AGENT},
        timeout=20,
        allow_redirects=False,
    )
    resp.raise_for_status()
    if resp.is_redirect:
        raise ValueError("X 搜索返回重定向")
    payload = resp.json()
    if not isinstance(payload, dict) or payload.get("status") == "error" or not isinstance(payload.get("tweets"), list):
        raise ValueError("X 搜索结果异常")
    tweets = payload["tweets"]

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
    *, today_sources: dict[str, list[str]] | None = None,
) -> tuple[list[RawItem], dict]:
    """
    遍历启用的信源抓取未读内容，并输出精确的信源健康核对状态 (source_status)，
    按规范化链接合并来源，独立记录每路抓取结果。
    """
    site_cfg = config.get("site", {})
    llm_cfg = config.get("llm", {})

    hours = override_hours or (
        site_cfg.get("watch_lookback_hours", 6)
        if watch_only
        else site_cfg.get("lookback_hours", 28)
    )
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    default_max_items = int(site_cfg.get("max_items_per_source", 15))
    max_chars = int(llm_cfg.get("max_input_chars_per_item", 350))
    today_sources = today_sources or {}

    collected: dict[str, RawItem] = {}
    notices: dict[tuple[str, str], dict] = {}
    source_details: list[dict] = []

    stats = {
        "sources_checked": 0,
        "sources_succeeded": 0,
        "sources_failed": [],
        "raw_fetched": 0,
        "skipped_seen": 0,
        "merged_duplicates": 0,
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
            elif stype == "mcm_notice":
                batch, ads = collect_mcm_notice(src, hours, max_items, max_chars, state_is_seen_fn)
            elif stype == "arxiv":
                batch, ads = collect_arxiv(src, hours, max_items, max_chars)
            elif stype == "hn_api":
                batch, ads = collect_hn_api(src, hours, max_items, max_chars)
            elif stype == "hf_papers":
                batch, ads = collect_hf_papers(src, hours, max_items, max_chars)
            elif stype == "jina_web":
                batch, ads = collect_jina_web(src, max_items, max_chars)
            elif stype == "twitter_api":
                batch, ads = collect_twitter_api(src, cutoff, max_items, max_chars)
            else:
                print(f"[WARN] 未知信源类型 {stype}: {src.get('name')}")
                continue

            stats["sources_succeeded"] += 1
            stats["pre_filtered_ads"] += ads
            stats["raw_fetched"] += len(batch) + ads

            new_from_src = 0
            for item in batch:
                if not item.title or not item.url:
                    continue
                if is_obvious_ad(item.title):
                    stats["pre_filtered_ads"] += 1
                    continue
                archived_today = item.id in today_sources
                if not archived_today and state_is_seen_fn(item.id):
                    stats["skipped_seen"] += 1
                    continue
                if src.get("official_notice") and src["name"] not in today_sources.get(item.id, []):
                    notices[(src["id"], item.id)] = {
                        "source": src["name"], "title": item.title,
                        "published_at": item.published_at, "url": item.url,
                    }
                if item.id in collected:
                    primary = collected[item.id]
                    primary.sources = list(dict.fromkeys(primary.sources + item.sources))
                    if not primary.published_at:
                        primary.published_at = item.published_at
                    stats["merged_duplicates"] += 1
                    continue
                collected[item.id] = item
                if not archived_today:
                    new_from_src += 1

            source_details.append(
                {
                    "id": src["id"],
                    "name": src["name"],
                    "category": src["category"],
                    "official_notice": bool(src.get("official_notice")),
                    "ok": True,
                    "fetched": len(batch),
                    "new": new_from_src,
                }
            )
            print(f"[OK] {src['name']}: 抓到 {len(batch)} 条 (新增未读 {new_from_src} 条)")
        except Exception as exc:
            err_msg = str(exc)
            print(f"[WARN] 信源抓取失败 [{src.get('name')}]: {err_msg}")
            stats["sources_failed"].append({"name": src.get("name", ""), "error": err_msg})
            source_details.append(
                {
                    "id": src.get("id", ""),
                    "name": src.get("name", ""),
                    "category": src.get("category", ""),
                    "official_notice": bool(src.get("official_notice")),
                    "ok": False,
                    "fetched": 0,
                    "new": 0,
                    "error": err_msg[:160],
                }
            )

    comp_sources = [s for s in source_details if s["official_notice"]]
    comp_ok_names = [s["name"] for s in comp_sources if s["ok"]]
    comp_fail_names = [s["name"] for s in comp_sources if not s["ok"]]

    stats["source_status"] = {
        "check_mode": "watch" if watch_only else "daily",
        "total_checked": stats["sources_checked"],
        "total_ok": stats["sources_succeeded"],
        "failed_names": [s["name"] for s in source_details if not s["ok"]],
        "competition_checked_ok": comp_ok_names,
        "competition_failed": comp_fail_names,
        "official_notices_found": list(notices.values()),
        "details": source_details,
    }
    return list(collected.values()), stats
