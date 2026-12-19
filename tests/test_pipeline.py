"""离线回归守卫。所有 HTTP 请求都由本地样本回答，文件写入独立临时目录。"""

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from collections import Counter
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
try:
    import requests
except ModuleNotFoundError:
    # 离线副本可直接使用 Python 所带 pip 中的 Requests 运行相同的 HTTP 样本。
    from pip._vendor import requests
    sys.modules["requests"] = requests

import collectors
import main
import notifier
import processor
from collectors import RawItem
from state import SECTION_KEYS, StateManager, card_id, make_item_id, normalize_url

CONFIG = tomllib.loads((ROOT / "config.toml").read_text())
SOURCES = {s["id"]: s for s in CONFIG["sources"] if s["enabled"]}
COMP = "competitions_and_baoyan"
TOOLS = "tools_and_ai"
WORKFLOW = (ROOT / ".github/workflows/daily-radar.yml").read_text()
HEALTH = {"total_ok": 2, "total_checked": 2, "failed_names": []}


def response(body, code=200):
    r = requests.Response()
    r.status_code = code
    r.url = "https://fixture.invalid/list"
    r._content = (body if isinstance(body, str) else json.dumps(body)).encode()
    r.headers["Date"] = "Fri, 11 Dec 2026 04:00:00 GMT"
    r.encoding = "utf-8"
    return r


def article(n, source="primary", category=TOOLS):
    url = f"https://example.org/article/{n}"
    return RawItem(make_item_id(url), f"文章 {n}", url, source, source, category, "", f"<p>摘要 {n}</p>")


def card(item, title=None):
    return {"title": title or item.title, "tag": "精选", "importance": 4, "summary": "一项更新",
            "highlights": ["可以用于对照"], "sources": [{"name": item.source_name, "url": item.url}]}


def report(day, items=(), cards=()):
    return {"date": day, "generated_at": day + "T08:00:00+08:00",
            "headline": "简报", "editor_note": "今日导读", "source_status": HEALTH.copy(),
            "stats": {"raw_scanned": len(items)}, "top_picks": [],
            "all_feed": [it.feed_entry() for it in items], "curation_status": "ready",
            "sections": {TOOLS: list(cards)}}


def model_response(category=TOOLS, title="选中的文章"):
    return {"sections": {category: [{"title": title, "summary": "研究结果", "tag": "研究",
                                      "importance": 4, "highlights": ["价值"], "ref_ids": [1]}]}}, {}, "fixture"


class OfflineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT)))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.http = self.enterContext(patch.object(
            requests.sessions.Session, "request", side_effect=AssertionError("单元测试禁止发起网络请求"),
        ))
        self.enterContext(patch.object(main, "ROOT_DIR", self.tmp))
        self.data = self.tmp / "web/data"
        self.day = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()

    def run_cli(self, *args):
        return main.main(["--config", str(ROOT / "config.toml"), *args])

    def archived(self):
        return json.loads((self.data / "archive" / f"{self.day}.json").read_text())

    def save(self, data):
        return StateManager(self.data).save_daily_report(self.day, data, CONFIG["site"])[1]

    def fixture_fetch(self, items):
        return patch.object(main, "fetch_all_sources", return_value=(
            items, {"raw_fetched": len(items), "source_status": HEALTH.copy()},
        ))


class SourceTests(OfflineCase):
    def test_enabled_sources_and_documentation(self):
        expected = {
            TOOLS: "aihot_news wx_qbitai wx_xinzhiyuan sspai_feed ruanyifeng_weekly hn_front_page github_trending product_hunt",
            "tactile_research": "arxiv_tactile nature_sensors ieee_robotics hf_daily_papers wx_jiqizhixin",
            COMP: "caairobot_official tianchi_ai wx_datawhale",
            "tech_news": "36kr_morning_brief 36kr_hot_list wx_chaping wx_geekpark ifanr_feed",
        }
        self.assertEqual(len([s for s in CONFIG["sources"] if s["enabled"]]), 21)
        self.assertEqual(set(SOURCES), set(" ".join(expected.values()).split()))
        for category, ids in expected.items():
            self.assertEqual({s["id"] for s in SOURCES.values() if s["category"] == category}, set(ids.split()))
        self.assertEqual({s["id"] for s in SOURCES.values() if s.get("watch")}, set(expected[COMP].split()))
        self.assertFalse(any(s.get("official_notice") for s in SOURCES.values()))
        self.assertFalse(SOURCES["wx_datawhale"]["official_notice"])
        self.assertEqual(CONFIG["llm"]["max_input_chars_per_item"], 350)
        self.assertEqual((SOURCES["hn_front_page"]["mode"], SOURCES["hn_front_page"]["min_points"]), ("front_page", 80))
        for term in ("piezoresistive", "tactile array", "flexible tactile", "soft actuator", "teleoperation"):
            self.assertIn(term, SOURCES["arxiv_tactile"]["query"])
        plan = (ROOT / "docs/方案.md").read_text()
        readme = (ROOT / "README.md").read_text()
        for source in SOURCES.values():
            self.assertIn(source["id"], plan)
            self.assertIn(source["name"], readme)
            if "url" in source:
                self.assertIn(source["url"], plan)
        for name in ("夕小瑶科技说", "PaperWeekly", "我爱计算机视觉", "小众软件", "阿虚同学", "IT之家"):
            self.assertIn(name, (ROOT / "config.toml").read_text())

    def test_undated_rss_cross_source_and_rule_filter(self):
        rss = """<rss><channel><item><title>Project</title><link>https://example.org/a?utm_source=x</link>
          <description>&lt;p&gt;first paragraph&lt;/p&gt;</description></item>
          <item><title>[广告] promo</title><link>https://example.org/ad</link></item>
          <item><title>Old</title><link>https://example.org/old</link><pubDate>2025-01-01</pubDate></item></channel></rss>"""
        atom = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Project again</title>
          <link rel="alternate" href="https://example.org/a#tracking"/></entry></feed>"""
        sources = [SOURCES["github_trending"], SOURCES["wx_datawhale"]]
        with patch.object(requests, "get", side_effect=[response(rss), response(atom)]):
            items, stats = collectors.fetch_all_sources({"sources": sources}, lambda _: False)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item.sources, [s["name"] for s in sources])
        self.assertEqual(item.id, make_item_id("https://example.org/a"))
        self.assertEqual(item.published_at, "")
        self.assertTrue(datetime.fromisoformat(item.first_seen_at).tzinfo)
        self.assertEqual(item.feed_entry()["brief"], "first paragraph")
        self.assertEqual(stats["pre_filtered_ads"], 1)
        self.assertEqual(stats["merged_duplicates"], 1)
        self.assertEqual(stats["source_status"]["official_notices_found"], [])

    def test_hf_paper_schema_and_dates(self):
        recent = "2026-12-11T02:30:00Z"
        papers = [{"paper": {"id": "2612.123", "title": "Soft sensor", "summary": "abstract", "publishedAt": recent}},
                  {"paper": {"id": "2612.456", "title": "Second"}, "publishedAt": recent},
                  {"paper": {"id": "old", "title": "Old", "publishedAt": "2023-01-01"}},
                  {"paper": {"title": "missing id"}}]
        with patch.object(requests, "get", return_value=response(papers)) as get:
            items, _ = collectors.collect_hf_papers(SOURCES["hf_daily_papers"], 28, 15, 350)
        self.assertEqual(get.call_args.args[0], "https://huggingface.co/api/daily_papers")
        self.assertEqual([i.url for i in items], ["https://huggingface.co/papers/2612.123", "https://huggingface.co/papers/2612.456"])
        self.assertEqual(items[0].summary, "abstract")
        self.assertEqual(items[0].published_at, "2026-12-11T02:30:00+00:00")

    def test_hn_front_page_min_points_and_discussion_link(self):
        hits = [{"title": "On threshold", "objectID": "123", "points": 80},
                {"title": "Below", "objectID": "456", "points": 79}]
        with patch.object(requests, "get", return_value=response({"hits": hits})) as get:
            items, _ = collectors.collect_hn_api(SOURCES["hn_front_page"], 28, 15, 350)
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], "https://hn.algolia.com/api/v1/search?tags=front_page&hitsPerPage=15")
        self.assertEqual([it.url for it in items], ["https://news.ycombinator.com/item?id=123"])

    def test_jina_filters_all_four_sources_and_keeps_longest_before_limit(self):
        fixtures = {
            "36kr_morning_brief": "https://36kr.com/p/123",
            "36kr_hot_list": "https://36kr.com/p/456",
            "caairobot_official": "https://www.caairobot.com/post/robot-finals",
            "tianchi_ai": "https://tianchi.aliyun.com/competition/entrance/123",
        }
        long_title = "本周赛事与产业文章的完整标题"
        for src_id, url in fixtures.items():
            with self.subTest(src_id=src_id):
                src = SOURCES[src_id]
                text = (f"[站点](https://example.org/p/321)\n[首页]({src['url']})\n"
                        f"![图片]({url}8)\n[图片文件]({url}.jpg)\n[【广告】课程]({url}9)\n"
                        f"[短题]({url}?utm_source=x)\n[另一篇文章]({url}7)\n[{long_title}]({url}#top)")
                with patch.object(requests, "get", return_value=response(text)) as get:
                    items, ads = collectors.collect_jina_web(src, 1, 350)
                self.assertEqual(get.call_args.args[0], f"https://r.jina.ai/{src['url']}")
                self.assertEqual([(i.title, i.url, i.published_at) for i in items], [(long_title, url, "")])
                self.assertEqual(ads, 1)

    def test_jina_html_fallback_applies_same_filter(self):
        html = """<a href="/login">登录网站导航</a><a href="/p/abc">非文章页</a>
            <a href="/p/123">快讯</a><a href="/p/123?utm_campaign=x"><b>A much longer headline</b></a>"""
        with patch.object(requests, "get", side_effect=[response("Reader unavailable", 503), response(html)]):
            items, _ = collectors.collect_jina_web(SOURCES["36kr_hot_list"], 15, 350)
        self.assertEqual([(i.title, i.url) for i in items], [("A much longer headline", "https://36kr.com/p/123")])

    def test_official_machine_records_independent_no_standing_competition_message(self):
        official = dict(SOURCES["wx_datawhale"], id="notice", name="比赛主办方", official_notice=True)
        community = SOURCES["wx_datawhale"]
        configs = {"sources": [official, community]}
        one = article(1, official["name"], COMP)
        two = article(2, community["name"], COMP)
        for result, failures, found in [(([one], 0), [], [one.title]), (([], 0), [], []),
                                        (requests.ConnectionError(), [official["name"]], [])]:
            with self.subTest(failures=failures, found=found):
                with patch.object(collectors, "collect_rss", side_effect=[result, ([two], 0)]):
                    _, stats = collectors.fetch_all_sources(configs, lambda _: False)
                status = stats["source_status"]
                self.assertEqual(status["competition_failed"], failures)
                self.assertEqual([n["title"] for n in status["official_notices_found"]], found)
                self.assertNotIn(community["name"], status["competition_checked_ok"])
                if found:
                    self.assertEqual(status["official_notices_found"][0], {
                        "source": official["name"], "title": one.title, "url": one.url, "published_at": one.published_at,
                    })
                daily = dict(report(self.day), source_status=status)
                _, md = notifier.build_daily_markdown(daily)
                self.assertNotRegex(md, r"竞赛核验|无新.*公告|未启用竞赛")
                self.assertEqual("未能读取" in md, bool(failures))
                if failures:
                    self.assertIn(official["name"], md)


class CurationTests(OfflineCase):
    def test_round_robin_within_sections_and_refill(self):
        items = [article(f"{s['id']}-{n}", s["id"], s["category"]) for s in SOURCES.values() for n in range(25)]
        pool = processor._select_balanced_batch(items)
        self.assertEqual(len({i.id for i in pool}), 60)
        self.assertEqual({i.source_id for i in pool}, set(SOURCES))
        self.assertEqual(Counter(i.category for i in pool), {COMP: 12, TOOLS: 20, "tactile_research": 12, "tech_news": 16})
        tools = [i for i in pool if i.category == TOOLS]
        self.assertEqual(len({i.source_id for i in tools[:8]}), 8)
        only_tools = [i for i in items if i.category == TOOLS]
        counts = Counter(i.source_id for i in processor._select_balanced_batch(only_tools))
        self.assertEqual((sum(counts.values()), max(counts.values()) - min(counts.values())), (60, 1))
        reduced = processor._select_balanced_batch(only_tools[:25] + only_tools[-2:])
        self.assertEqual(len(reduced), 27)
        self.assertNotEqual(reduced[0].source_id, reduced[1].source_id)

    def test_fallback_limits_prompt_all_sources_and_stable_card_id(self):
        one, two = article(1), article(2)
        one.summary = "甲" * 351
        one.sources += ["转载源"]
        parsed, _, _ = model_response()
        parsed["sections"][TOOLS][0]["ref_ids"] = [1, 2]
        with patch.dict(os.environ, {"GEMINI_API_KEY": "x", "DEEPSEEK_API_KEY": "x"}), \
             patch.object(processor, "_call_gemini", side_effect=ValueError()), \
             patch.object(processor, "_call_deepseek", return_value=(parsed, {}, "second")) as llm:
            result, _ = processor.curate_with_llm([one, two], CONFIG, self.day, {"source_status": HEALTH})
        prompt = llm.call_args.args[-2]
        self.assertIn("甲" * 350, prompt)
        self.assertNotIn("甲" * 351, prompt)
        c = result["sections"][TOOLS][0]
        self.assertEqual(c["id"], one.id)
        self.assertEqual(set(c), {"id", "tag", "title", "summary", "importance", "highlights", "sources"})
        self.assertEqual([s["url"] for s in c["sources"]], [one.url, one.url, two.url])
        self.assertTrue(all(i["curated"] for i in result["all_feed"]))
        self.assertEqual(card_id({"title": "Only a title", "sources": []}), make_item_id("", "Only a title"))

    def test_both_provider_output_limits(self):
        parsed, _, _ = model_response()
        text = json.dumps(parsed)
        with patch.object(requests, "post", side_effect=[
            response({"candidates": [{"content": {"parts": [{"text": text}]}}]}),
            response({"choices": [{"message": {"content": text}}]}),
        ]) as post:
            processor._call_gemini("k", "model", "system", "prompt", 0.2)
            processor._call_deepseek("k", "https://fixture.invalid", "model", "system", "prompt", 0.2)
        self.assertEqual(post.call_args_list[0].kwargs["json"]["generationConfig"]["maxOutputTokens"], 4096)
        self.assertEqual(post.call_args_list[1].kwargs["json"]["max_tokens"], 4096)


class ArchiveTests(OfflineCase):
    def test_same_day_lossless_merge_and_curated_recalculation(self):
        a, b, c, unselected = [article(n) for n in range(4)]
        a.first_seen_at = "2026-12-11T07:00:00+08:00"
        a.summary = "<style>ignore</style><p>" + ("净" * 190) + "</p>"
        first = report(self.day, [a, b, unselected], [card(a)])
        first["all_feed"][2]["curated"] = True
        before = self.save(first)
        a.sources.append("second")
        a.first_seen_at = "2026-12-11T11:00:00+08:00"
        expanded = card(a, "同一事件的新标题")
        expanded["sources"].append({"name": "更新源", "url": b.url + "?utm_source=new"})
        after = self.save(report(self.day, [a, c], [expanded, card(c)]))
        feed = {e["id"]: e for e in after["all_feed"]}
        self.assertEqual(set(feed), {a.id, b.id, c.id, unselected.id})
        self.assertEqual(feed[a.id]["sources"], ["primary", "second"])
        self.assertEqual(feed[a.id]["first_seen_at"], before["all_feed"][0]["first_seen_at"])
        self.assertEqual(feed[a.id]["brief"], "净" * 120)
        self.assertEqual(set(feed[a.id]), {
            "id", "title", "url", "sources", "source_name", "category", "published_at", "first_seen_at", "brief", "curated",
        })
        self.assertEqual({k for k, v in feed.items() if v["curated"]}, {a.id, b.id, c.id})
        self.assertEqual((after["stats"]["all_feed_count"], after["stats"]["final_curated"]), (4, 2))
        self.assertEqual(after["sections"][TOOLS][0]["id"], a.id)
        self.assertEqual(len(after["sections"][TOOLS][0]["sources"]), 2)
        self.assertEqual(after, self.archived())

    def test_historical_archive_without_all_feed_or_card_id(self):
        legacy = json.loads((ROOT / "web/data/archive/2026-12-02.json").read_text())
        legacy.update(date=self.day, daily_pushed=True)
        self.assertNotIn("all_feed", legacy)
        state = StateManager(self.data)
        archive = state.archive_dir / f"{self.day}.json"
        archive.write_text(json.dumps(legacy))
        item = article(1)
        merged = self.save(report(self.day, [item], [card(item)]))
        self.assertEqual(merged["push_status"], "sent")
        self.assertTrue(merged["daily_pushed"])
        self.assertEqual(merged["all_feed"], [dict(item.feed_entry(), curated=True)])
        self.assertTrue(all(c["id"] for cards in merged["sections"].values() for c in cards))
        self.assertIn(legacy["sections"][TOOLS][0]["title"], [c["title"] for c in merged["sections"][TOOLS]])
        self.assertEqual(merged["stats"]["final_curated"], sum(map(len, merged["sections"].values())))

    def test_calendar_window_cross_day_search_index_and_dedup(self):
        state = StateManager(self.data)
        last = date.fromisoformat(self.day)
        repeated = article("shared")
        for ago in (80, 30, 29, 5, 0):
            day = (last - timedelta(days=ago)).isoformat()
            daily = report(day, cards=[card(article(ago)), card(repeated)])
            if ago:
                daily.pop("all_feed")
                (state.archive_dir / f"{day}.json").write_text(json.dumps(daily))
            else:
                state.save_daily_report(day, daily, {})
        index = json.loads((self.data / "search_index.json").read_text())
        self.assertEqual(index["days"], 30)
        self.assertTrue(datetime.fromisoformat(index["updated_at"]).tzinfo)
        self.assertEqual(set(index), {"updated_at", "days", "items"})
        items = index["items"]
        self.assertEqual(len(items), 4)
        self.assertEqual({i["id"] for i in items}, {article(29).id, article(5).id, article(0).id, repeated.id})
        self.assertEqual(next(i["date"] for i in items if i["id"] == repeated.id), self.day)
        self.assertEqual(set(items[0]), {"id", "date", "category", "tag", "title", "summary", "sources", "importance"})
        old = (state.archive_dir / f"{last - timedelta(days=29)}.json").read_text()
        self.assertNotIn('"all_feed"', old)

    def test_seen_retention_on_read_and_write(self):
        now = datetime.now(timezone.utc)
        state = StateManager(self.data)
        for age in (0, 15, 44, 45, 46):
            state.mark_seen([str(age)], now - timedelta(days=age))
        state.save_seen(now)
        self.assertEqual(set(json.loads(state.seen_path.read_text())), {"0", "15", "44", "45"})
        state.seen_path.write_text(json.dumps({"44": (now - timedelta(days=44)).isoformat(),
                                              "46": (now - timedelta(days=46)).isoformat()}))
        restored = StateManager(self.data)
        self.assertTrue(restored.is_seen("44"))
        self.assertFalse(restored.is_seen("46"))


class PipelineTests(OfflineCase):
    def test_degraded_two_stage_archive_seen_order_and_wechat_link(self):
        items = [article(i) for i in range(79)]
        def limited(*args):
            initial = self.archived()
            self.assertEqual(initial["curation_status"], "pending")
            self.assertEqual(initial["stats"]["all_feed_count"], 79)
            self.assertEqual(initial["source_status"]["total_ok"], 2)
            self.assertFalse((self.data / "seen_ids.json").exists())
            raise requests.HTTPError("HTTP 429")

        with self.fixture_fetch(items), patch.dict(os.environ, {"GEMINI_API_KEY": "x", "DEEPSEEK_API_KEY": "x"}), \
             patch.object(processor, "_call_gemini", side_effect=limited) as first, \
             patch.object(processor, "_call_deepseek", side_effect=requests.Timeout()) as second, \
             patch.object(main, "send_wechat_notification") as send:
            self.assertEqual(self.run_cli("--mode", "daily", "--no-notify"), 0)
            first.assert_called_once()
            second.assert_called_once()
            send.assert_not_called()
        saved = self.archived()
        self.assertEqual(saved["curation_status"], "degraded")
        self.assertEqual(saved["headline"], "今日全网速览已更新，AI 精读因接口限流暂缺")
        self.assertEqual(saved["headline"], saved["editor_note"])
        self.assertEqual(saved["stats"]["raw_scanned"], 79)
        self.assertEqual(saved["stats"]["final_curated"], 0)
        self.assertEqual(saved["stats"]["all_feed_count"], 79)
        self.assertEqual(saved["source_status"]["total_ok"], 2)
        self.assertEqual(set(json.loads((self.data / "seen_ids.json").read_text())), {e["id"] for e in saved["all_feed"]})
        with patch.dict(os.environ, {"SITE_BASE_URL": "https://radar.invalid/site"}):
            self.assertEqual(self.run_cli("--mode", "notify-only", "--dry-run"), 0)
        md = (self.data / "latest_wechat_preview.md").read_text()
        self.assertIn("今日全网速览已更新，AI 精读暂缺", md)
        self.assertIn(f"https://radar.invalid/site/?date={self.day}", md)
        self.assertIn("全网速览 79 条", md)
        self.assertEqual(self.archived()["push_status"], "none")

    def test_failed_archive_never_marks_seen_and_interrupted_draft_can_resume(self):
        items = [article(1)]
        with self.fixture_fetch(items), patch.object(StateManager, "save_daily_report", side_effect=OSError("full")), \
             patch.object(main, "curate_with_llm") as llm:
            with self.assertRaises(OSError):
                self.run_cli("--no-notify")
            llm.assert_not_called()
        self.assertFalse((self.data / "seen_ids.json").exists())

        save = StateManager.save_daily_report
        def interrupt_second(manager, day, value, *args, **kwargs):
            if value["curation_status"] != "pending":
                raise OSError("final write failed")
            return save(manager, day, value, *args, **kwargs)
        with self.fixture_fetch(items), patch.object(StateManager, "save_daily_report", interrupt_second):
            with self.assertRaises(OSError):
                self.run_cli("--no-notify")
        self.assertEqual(self.archived()["curation_status"], "pending")
        self.assertFalse((self.data / "seen_ids.json").exists())
        with self.fixture_fetch([]), patch.dict(os.environ, {"GEMINI_API_KEY": "x"}), \
             patch.object(processor, "_call_gemini", return_value=model_response()):
            self.assertEqual(self.run_cli("--no-notify"), 0)
        self.assertEqual(self.archived()["curation_status"], "ready")
        self.assertTrue(self.archived()["all_feed"][0]["curated"])
        self.assertEqual(set(json.loads((self.data / "seen_ids.json").read_text())), {items[0].id})

    def test_collector_rerun_updates_attribution_of_seen_article(self):
        source = SOURCES["github_trending"]
        other = SOURCES["wx_qbitai"]
        first, second = article("repo", source["name"]), article("repo", other["name"])
        def collect(src, *args):
            return ([first] if src["id"] == source["id"] else [second]), 0
        config = dict(CONFIG, sources=[source])
        with patch.object(main.tomllib, "load", return_value=config), patch.object(collectors, "collect_rss", side_effect=collect):
            self.run_cli("--no-notify")
            original = self.archived()["all_feed"][0]
            config["sources"] = [source, other]
            self.run_cli("--no-notify")
        daily = self.archived()
        self.assertEqual(daily["stats"]["all_feed_count"], 1)
        self.assertEqual(daily["all_feed"][0]["sources"], [source["name"], other["name"]])
        self.assertEqual(daily["all_feed"][0]["first_seen_at"], original["first_seen_at"])
        self.assertEqual(daily["curation_status"], "degraded")

    def test_quiet_watch_writes_no_archive_seen_or_delivery(self):
        out = self.tmp / "outputs"
        with self.fixture_fetch([]), patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}), \
             patch.object(main, "send_wechat_notification") as send, patch.object(main, "curate_with_llm") as llm:
            self.assertEqual(self.run_cli("--mode", "watch", "--scheduled"), 0)
        llm.assert_not_called()
        send.assert_not_called()
        self.assertFalse(list(self.data.rglob("*.json")))
        self.assertIn("archive_written=false", out.read_text())
        self.assertIn("notification=none", out.read_text())

    def test_watch_new_feed_zero_picks_is_archived_without_notification(self):
        it = article(1, "社区", COMP)
        with self.fixture_fetch([it]), patch.dict(os.environ, {"GEMINI_API_KEY": "x"}), \
             patch.object(processor, "_call_gemini", return_value=({"sections": {COMP: []}}, {}, "fixture")), \
             patch.object(main, "send_wechat_notification") as send:
            self.assertEqual(self.run_cli("--mode", "watch"), 0)
        self.assertFalse(self.archived()["all_feed"][0]["curated"])
        self.assertEqual(set(json.loads((self.data / "seen_ids.json").read_text())), {it.id})
        send.assert_not_called()

    def test_watch_after_sent_daily_only_notifies_new_cards(self):
        old = article("old", "赛事", COMP)
        prev = report(self.day, [old])
        prev.update(push_status="sent", daily_pushed=True, sections={COMP: [card(old)]})
        self.save(prev)
        new = article("new", "社区", COMP)
        output = self.tmp / "outputs"
        with self.fixture_fetch([new]), patch.dict(os.environ, {"GEMINI_API_KEY": "x", "GITHUB_OUTPUT": str(output)}), \
             patch.object(processor, "_call_gemini", return_value=model_response(COMP, "新竞赛")):
            self.assertEqual(self.run_cli("--mode", "watch", "--scheduled", "--no-notify"), 0)
        values = dict(line.split("=", 1) for line in output.read_text().splitlines())
        self.assertEqual(values["notification"], "watch")
        self.assertEqual(json.loads(values["watch_ids"]), [new.id])
        before = (self.data / "archive" / f"{self.day}.json").read_bytes()
        with patch.dict(os.environ, {"RADAR_WATCH_IDS": values["watch_ids"], "RADAR_ARCHIVE_DATE": values["archive_date"]}), \
             patch.object(main, "send_wechat_notification", return_value=True) as send:
            self.assertEqual(self.run_cli("--mode", "notify-only", "--scheduled"), 0)
        self.assertTrue(send.call_args.kwargs["watch_mode"])
        self.assertEqual([c["title"] for c in send.call_args.args[0]["sections"][COMP]], ["新竞赛"])
        self.assertEqual(before, (self.data / "archive" / f"{self.day}.json").read_bytes())
        self.assertEqual(self.archived()["push_status"], "sent")

    def test_demo_never_writes_to_production(self):
        self.save(report(self.day))
        before = {p: p.read_bytes() for p in self.data.rglob("*") if p.is_file()}
        self.assertEqual(self.run_cli("--mode", "demo"), 0)
        self.assertEqual(before, {p: p.read_bytes() for p in self.data.rglob("*") if p.is_file()})
        preview = self.tmp / "web/preview_data"
        demo = json.loads((preview / "archive" / f"{self.day}.json").read_text())
        self.assertEqual(len(demo["all_feed"]), demo["stats"]["all_feed_count"])
        self.assertTrue((preview / "search_index.json").is_file())
        self.assertTrue((preview / "latest_wechat_preview.md").is_file())

    def test_minute_card_has_three_picks_counts_and_link(self):
        daily = report(self.day, [article(i) for i in range(6)])
        daily["top_picks"] = [{"title": f"推荐{i}", "what": "发生", "why": "价值", "url": article(i).url} for i in range(4)]
        daily["stats"]["final_curated"] = 4
        _, md = notifier.build_daily_markdown(daily, "https://radar.invalid")
        self.assertEqual(md.count("发生了什么"), 3)
        self.assertEqual(md.count("为什么值得看"), 3)
        for phrase in ("信源在线 2/2", "精选 4 条", "全网速览 6 条", f"https://radar.invalid/?date={self.day}"):
            self.assertIn(phrase, md)
        self.assertNotRegex(md, "推荐3|核验|无新公告")


class DeliveryTests(OfflineCase):
    def test_sent_pending_and_legacy_sent_block_scheduled_collection_and_delivery(self):
        state = StateManager(self.data)
        path = state.archive_dir / f"{self.day}.json"
        for fields in ({"push_status": "sent"}, {"push_status": "pending"}, {"daily_pushed": True}):
            with self.subTest(fields=fields):
                path.write_text(json.dumps(dict(report(self.day), **fields)))
                before = path.read_bytes()
                with patch.object(main, "fetch_all_sources") as fetch, patch.object(main, "send_wechat_notification") as send:
                    self.assertEqual(self.run_cli("--scheduled", "--no-notify"), 0)
                    self.assertEqual(self.run_cli("--mode", "notify-only", "--scheduled"), 0)
                fetch.assert_not_called()
                send.assert_not_called()
                self.assertEqual(path.read_bytes(), before)

    def test_pending_checkpoint_precedes_request_and_sent_receipt(self):
        self.save(report(self.day, [article(1)]))
        events = []
        def checkpoint(cmd, check):
            self.assertTrue(check)
            self.assertEqual(Path(cmd[-1]).name, "persist-data.sh")
            self.assertEqual(self.archived()["push_status"], "pending")
            events.append("durable pending")
        def accepted(url, **kwargs):
            self.assertEqual(events, ["durable pending"])
            self.assertEqual(url, notifier.WXPUSHER_API)
            self.assertIn(self.day, kwargs["json"]["url"])
            self.assertFalse(self.archived()["daily_pushed"])
            events.append("wx")
            return response({"code": 1000})
        env = {"RADAR_DATA_WORKTREE": str(self.tmp), "WXPUSHER_APP_TOKEN": "x",
               "WXPUSHER_UIDS": "example", "SITE_BASE_URL": "https://radar.invalid"}
        with patch.dict(os.environ, env), patch.object(main.subprocess, "run", side_effect=checkpoint), \
             patch.object(requests, "post", side_effect=accepted):
            self.assertEqual(self.run_cli("--mode", "notify-only", "--scheduled"), 0)
            self.assertEqual(self.run_cli("--mode", "notify-only", "--scheduled"), 0)
        self.assertEqual(events, ["durable pending", "wx"])
        self.assertEqual(self.archived()["push_status"], "sent")
        self.assertTrue(self.archived()["daily_pushed"])

    def test_checkpoint_failure_prevents_any_wxpusher_request(self):
        self.save(report(self.day))
        with patch.dict(os.environ, {"RADAR_DATA_WORKTREE": "fixture"}), \
             patch.object(main.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "git push")), \
             patch.object(main, "send_wechat_notification") as send:
            self.assertEqual(self.run_cli("--mode", "notify-only"), 1)
        self.assertEqual(self.archived()["push_status"], "failed")
        send.assert_not_called()

    def test_timeout_keeps_pending_explicit_failure_can_retry(self):
        state = StateManager(self.data)
        for error, status in [(requests.Timeout(), "pending"), (requests.ConnectionError(), "failed"),
                              (response({"code": 1001}), "failed"), (response({}, 503), "failed")]:
            with self.subTest(status=status, error=type(error).__name__):
                state.save_daily_report(self.day, report(self.day), {}, merge_existing=False)
                with patch.dict(os.environ, {"WXPUSHER_APP_TOKEN": "x", "WXPUSHER_UIDS": "example"}), \
                     patch.object(requests, "post", side_effect=[error, response({"code": 1000})]) as post:
                    self.assertEqual(self.run_cli("--mode", "notify-only", "--scheduled"), 1)
                    self.assertEqual(self.archived()["push_status"], status)
                    self.assertFalse(self.archived()["daily_pushed"])
                    self.assertEqual(self.run_cli("--mode", "notify-only", "--scheduled"), 0)
                    self.assertEqual(post.call_count, 1 if status == "pending" else 2)

    def test_workflow_order_skip_guards_and_data_branch_only(self):
        dispatch = WORKFLOW.split("workflow_dispatch:", 1)[1].split("permissions:", 1)[0]
        self.assertNotIn("demo", WORKFLOW.lower())
        self.assertIn("options: [daily, watch]", dispatch)
        self.assertRegex(dispatch, r"scheduled:[\s\S]+?type: boolean\s+default: false")
        markers = ["refs/remotes/origin/radar-data", "python3 -m unittest discover -s tests -v",
                   'python src/main.py --mode "$MODE" --no-notify', "bash .github/scripts/persist-data.sh",
                   "actions/upload-pages-artifact@v5", "actions/deploy-pages@v5", "id: verify",
                   "python src/main.py --mode notify-only"]
        offsets = [WORKFLOW.index(marker) for marker in markers]
        self.assertEqual(offsets, sorted(offsets))
        self.assertGreater(WORKFLOW.rindex("bash .github/scripts/persist-data.sh"), offsets[-1])
        self.assertEqual(WORKFLOW.count("if: steps.collect.outputs.archive_written == 'true'"), 4)
        self.assertIn("steps.verify.outcome == 'success'", WORKFLOW)
        self.assertIn("steps.collect.outputs.notification != 'none'", WORKFLOW)
        self.assertIn("steps.notify.outcome == 'failure'", WORKFLOW)
        self.assertIn("github.event_name == 'schedule' || inputs.scheduled", WORKFLOW)
        self.assertEqual(WORKFLOW.count("flags+=(--scheduled)"), 2)
        script = (ROOT / ".github/scripts/persist-data.sh").read_text()
        self.assertEqual([line.strip() for line in script.splitlines() if " push " in line],
                         ['git -C "$target" push origin HEAD:refs/heads/radar-data'])
        self.assertNotRegex(WORKFLOW, r"git push[^\n]+main")

    def test_pages_probe_retries_stale_200_and_times_out_offline(self):
        import textwrap
        probe = WORKFLOW.split("id: verify", 1)[1].split("run: |\n", 1)[1].split("\n      - name:", 1)[0]
        script = textwrap.dedent(probe)
        self.save(report(self.day))
        bindir = self.tmp / "bin"
        bindir.mkdir()
        curl = bindir / "curl"
        curl.write_text("""#!/bin/bash
n=$(cat count)
echo $((n + 1)) > count
if [[ "$n" == 0 ]]; then echo 404; exit 0; fi
if [[ "$n" == 1 || "$STALE" == yes ]]; then echo stale > "$RUNNER_TEMP/online.json"
else cp "web/data/archive/$DAY.json" "$RUNNER_TEMP/online.json"; fi
echo 200
""")
        curl.chmod(0o755)
        sleep = bindir / "sleep"
        sleep.write_text("#!/bin/sh\nexit 0\n")
        sleep.chmod(0o755)
        for stale, rc, attempts in (("no", 0, 3), ("yes", 1, 12)):
            (self.tmp / "count").write_text("0")
            result = subprocess.run(["/bin/bash", "-ec", script], cwd=self.tmp, capture_output=True, text=True,
                                    env={"PATH": f"{bindir}:/bin:/usr/bin", "SITE_BASE_URL": "https://example.invalid",
                                         "DAY": self.day, "RUNNER_TEMP": str(self.tmp), "GITHUB_RUN_ID": "1",
                                         "GITHUB_RUN_ATTEMPT": "1", "STALE": stale})
            self.assertEqual(result.returncode, rc, result.stderr + result.stdout)
            self.assertEqual(int((self.tmp / "count").read_text()), attempts)
            self.assertIn("HTTP 200，线上归档与本轮发布一致" if not rc else "线上归档核验超时", result.stdout)


class CuratedXTest(unittest.TestCase):
    def collect(self):
        source = {"accounts": ["@alice"], "category": TOOLS, "id": "x_curated_builders"}
        return collectors.collect_twitter_api(source, datetime(2026, 1, 1, tzinfo=timezone.utc), 1, 40)

    @patch.dict(os.environ, {"BLIPBIRD_API_KEY": " new ", "TWITTER_API_IO_KEY": "old"})
    def test_search_uses_one_page_and_separate_key(self):
        tweet = {"author": {"userName": "alice"}, "id": "17", "text": "original post " * 4}
        body = {"tweets": [tweet], "has_next_page": True, "next_cursor": "more"}
        with patch.object(requests, "get", return_value=response(body)) as get:
            items, _ = self.collect()
        self.assertEqual(items[0].url, "https://x.com/alice/status/17")
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], "https://api.blipbird.com/twitter/tweet/advanced_search")
        self.assertEqual(get.call_args.kwargs["headers"]["X-API-Key"], "new")
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertIn("from:alice", get.call_args.kwargs["params"]["query"])

    @patch.dict(os.environ, {"BLIPBIRD_API_KEY": " ", "TWITTER_API_IO_KEY": "old"})
    def test_legacy_410_does_not_switch_hosts(self):
        with patch.object(requests, "get", return_value=response({}, 410)) as get:
            with self.assertRaises(requests.HTTPError):
                self.collect()
        get.assert_called_once()
        self.assertIn("api.twitterapi.io/", get.call_args.args[0])

    @patch.dict(os.environ, {}, clear=True)
    def test_unconfigured_and_failed_are_distinct(self):
        with patch.object(requests, "get", return_value=response({"status": "error", "tweets": []})) as get:
            self.assertEqual(self.collect(), ([], 0))
            get.assert_not_called()
            os.environ["BLIPBIRD_API_KEY"] = "fake"
            with self.assertRaises(ValueError):
                self.collect()


if __name__ == "__main__":
    unittest.main()
