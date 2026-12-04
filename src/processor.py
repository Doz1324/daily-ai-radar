"""
AI 主编大脑模块 (Processor)
支持双引擎自动降级策略（优先免费 Gemini，自动兜底 DeepSeek）：
1. 仅返回本次实际送入模型精读的候选 ID 列表 (processed_ids)，未排进批次的溢出文章绝不误标已读
2. 严禁编造“省下X小时”等不可测数字，附带真实信源核对状态 (source_status)
3. 同时产出【微信端 Top 3 一句话速览 (top_picks)】与【网页端四大板块深度卡片 (sections)】
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from typing import Any

import requests

from collectors import RawItem

SECTION_KEYS = [
    "competitions_and_baoyan",
    "tools_and_ai",
    "tactile_research",
    "tech_news",
]


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(text[start : end + 1])
        raise


def _select_balanced_batch(items: list[RawItem], max_total: int = 60) -> list[RawItem]:
    """按四大板块均衡采样，确保触觉传感与竞赛条目绝不被泛科技新闻挤掉；未选中的留待下次处理。"""
    if len(items) <= max_total:
        return items

    buckets: dict[str, list[RawItem]] = {k: [] for k in SECTION_KEYS}
    others: list[RawItem] = []
    for it in items:
        if it.category in buckets:
            buckets[it.category].append(it)
        else:
            others.append(it)

    selected: list[RawItem] = []
    priority_quotas = {
        "competitions_and_baoyan": 12,
        "tactile_research": 12,
        "tools_and_ai": 20,
        "tech_news": 16,
    }
    leftovers: list[RawItem] = []
    for key in SECTION_KEYS:
        quota = priority_quotas[key]
        selected.extend(buckets[key][:quota])
        leftovers.extend(buckets[key][quota:])

    leftovers.extend(others)
    remaining_slots = max(0, max_total - len(selected))
    selected.extend(leftovers[:remaining_slots])
    return selected


def _call_gemini(
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": {
            "temperature": temperature,
            "maxOutputTokens": 8192,
            "responseMimeType": "application/json",
        },
    }

    models_to_try = [model]
    for fallback_m in ["gemini-3.5-flash-lite", "gemini-3.8-flash"]:
        if fallback_m not in models_to_try:
            models_to_try.append(fallback_m)

    if api_key.startswith("AQ."):
        base_templates = [
            "https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent",
            "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
        ]
    else:
        base_templates = [
            "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            "https://aiplatform.googleapis.com/v1/publishers/google/models/{model}:generateContent",
        ]

    last_err = ""
    for tmpl in base_templates:
        for m in models_to_try:
            url = tmpl.format(model=m)
            try:
                resp = requests.post(
                    url,
                    params={"key": api_key},
                    headers={"Content-Type": "application/json"},
                    json=body,
                    timeout=120,
                )
                if not resp.ok:
                    last_err = f"{m} HTTP {resp.status_code}: {resp.text[:220]}"
                    continue
                data = resp.json()
                candidates = data.get("candidates") or []
                if not candidates:
                    last_err = f"{m}: empty candidates"
                    continue
                parts = (candidates[0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts if "text" in p)
                parsed = _extract_json_object(text)
                meta = data.get("usageMetadata") or {}
                usage = {
                    "prompt_tokens": meta.get("promptTokenCount", 0),
                    "completion_tokens": meta.get("candidatesTokenCount", 0),
                }
                return parsed, usage, f"Gemini ({m})"
            except Exception as exc:
                last_err = f"{m} exception: {exc}"

    raise RuntimeError(f"Gemini 调用未成功 ({last_err})")


def _call_deepseek(
    api_key: str,
    base_url: str,
    preferred_model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    endpoint = f"{base_url.rstrip('/')}/chat/completions"
    models_to_try = [preferred_model]
    if "deepseek-chat" not in models_to_try:
        models_to_try.append("deepseek-chat")

    last_err = ""
    for m in models_to_try:
        payload: dict[str, Any] = {
            "model": m,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": temperature,
            "max_tokens": 4096,
            "response_format": {"type": "json_object"},
        }
        try:
            resp = requests.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=120,
            )
            if not resp.ok:
                last_err = f"{m} HTTP {resp.status_code}: {resp.text[:220]}"
                if m != "deepseek-chat" and resp.status_code in {400, 404}:
                    print(f"[INFO] 模型 '{m}' 在 DeepSeek 官方接口不存在，自动切换为官方 'deepseek-chat'...")
                    continue
                resp.raise_for_status()

            resp_data = resp.json()
            content = resp_data["choices"][0]["message"]["content"]
            parsed = _extract_json_object(content)
            return parsed, resp_data.get("usage", {}), f"DeepSeek ({m})"
        except Exception as exc:
            last_err = f"{m}: {exc}"

    raise RuntimeError(f"DeepSeek 调用失败 ({last_err})")


def curate_with_llm(
    items: list[RawItem],
    config: dict,
    date_str: str,
    fetch_stats: dict,
    watch_mode: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """
    按「Gemini 免费优先 → DeepSeek 自动兜底」策略完成去噪、合并与精读。
    返回: (report_dict, processed_item_ids) —— 仅返回实际交给模型处理过的条目 ID！
    """
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model = (
        os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    )

    deepseek_key = (
        os.getenv("DEEPSEEK_API_KEY", "").strip()
        or os.getenv("LLM_API_KEY", "").strip()
    )
    llm_cfg = config.get("llm", {})
    deepseek_base = (
        os.getenv("DEEPSEEK_BASE_URL", "").strip()
        or os.getenv("LLM_BASE_URL", "").strip()
        or llm_cfg.get("base_url", "https://api.deepseek.com")
    )
    deepseek_model = (
        os.getenv("DEEPSEEK_MODEL", "").strip()
        or os.getenv("LLM_MODEL", "").strip()
        or llm_cfg.get("model", "deepseek-chat")
    )
    temperature = float(llm_cfg.get("temperature", 0.2))

    if not gemini_key and not deepseek_key:
        raise RuntimeError(
            "未检测到 GEMINI_API_KEY 或 DEEPSEEK_API_KEY！请在 .env 或 GitHub Secrets 中配置。"
        )

    batch = _select_balanced_batch(items, max_total=60)
    processed_ids = [it.id for it in batch]
    if not batch:
        return build_empty_report(date_str, fetch_stats, watch_mode), []

    profile_cfg = config.get("profile", {})
    reader_bio = profile_cfg.get("reader_bio", "").strip()
    noise_rules = profile_cfg.get("noise_filter_rules", "").strip()

    indexed_lines: list[str] = []
    id_map: dict[int, RawItem] = {}
    for idx, item in enumerate(batch, start=1):
        id_map[idx] = item
        indexed_lines.append(
            f"[#{idx}] 来源:{item.source_name} | 预设分类:{item.category}\n"
            f"标题: {item.title}\n"
            f"内容摘要: {item.summary}\n"
        )

    mode_instruction = (
        "当前为【白天重点竞赛/通知巡检模式】：只保留真正具有时效性或高价值的学科竞赛报名/赛题通知、核心科研干货；如果全都是普通水文或卖课广告，允许返回空数组！"
        if watch_mode
        else "当前为【每日全景早报模式】：请将筛选合并后的精华内容分配到对应的 4 个板块中（某板块今日若无匹配高质量内容，直接返回 `[]`，宁缺毋滥）。"
    )

    system_prompt = f"""你是一位严谨、克制的个人 AI 科技与科研情报主编。

【读者画像与核心关注】
{reader_bio}

{noise_rules}

【编排与合并准则】
1. {mode_instruction}
2. 跨源同事件合并：若多条输入讲的是同一件事/同一个新工具/同一个新模型，必须合并为 1 个条目，并在 `ref_ids` 中填入所有相关输入的编号（如 `[2, 7]`）。
3. 英文内容本地化：arXiv 英文论文或 Hacker News 英文工具贴一律翻译提炼为自然、准确的中文（保留专有名词如 GelSight, Claude, MEMS 等）。
4. 实事求是，拒绝虚构数字：**严禁**在 `headline` 或 `editor_note` 中编造“帮你省下X小时/X分钟”等无法实测的时间估算数字！`editor_note` 只客观说明今日重点看哪两项、过滤了哪类噪音即可。
5. 微信端 Top 3 精选 (`top_picks`)：从今日所有入围内容中挑出**最值得读者优先看的最多 3 条**（优先考虑重要竞赛新通知、契合触觉传感与反馈的重磅突破、能直接上手提效的好工具），每条严格给出：
   - `what`：一句话（35字内）讲清发生了什么 / 这是什么研究或工具；
   - `why`：一句话（35字内）讲清为什么值得读者点开（对触觉课题组、大二备赛或日常科研效率的具体价值）。
6. 网页端完整卡片 (`sections`) 中每个条目的 `highlights` 给出 2~3 条结构化要点：
   - `tools_and_ai`：写明「解决痛点」「核心用法/亮点」
   - `tactile_research`：写明「传感/反馈方案」「核心创新点/指标」「课题组启发」
   - `competitions_and_baoyan`：写明「发布日期与适用对象」「截止时间或核心建议」
   - `tech_news`：写明「核心事实」「行业影响」

请严格输出合法的 JSON 对象（不要包含任何额外解释），格式如下：
{{
  "headline": "25字以内客观概括今日最核心的1~2个看点",
  "editor_note": "1~2句话客观导读（点出今日最值得看的方向与过滤掉的主要噪音类型，不要写省了多少分钟）",
  "ai_filtered_noise_count": 0,
  "merged_duplicates_count": 0,
  "top_picks": [
    {{
      "title": "精炼中文标题",
      "tag": "4~6字标签",
      "what": "一句话发生了什么",
      "why": "一句话为什么值得你点开",
      "ref_ids": [1]
    }}
  ],
  "sections": {{
    "competitions_and_baoyan": [],
    "tools_and_ai": [],
    "tactile_research": [],
    "tech_news": []
  }}
}}"""

    user_prompt = (
        f"日期：{date_str}\n"
        f"以下是今日新采集到的 {len(batch)} 条原始候选内容（共采集未读 {len(items)} 条，本次处理前 {len(batch)} 条），请完成去广告降噪、同事件合并与精读：\n\n"
        + "\n---\n".join(indexed_lines)
    )

    parsed: dict[str, Any] | None = None
    usage: dict[str, Any] = {}
    used_provider = ""

    if gemini_key:
        try:
            print(f"[AI] 优先尝试免费 Gemini 接口 ({gemini_model})...")
            parsed, usage, used_provider = _call_gemini(
                gemini_key, gemini_model, system_prompt, user_prompt, temperature
            )
            print(f"[OK] 已使用免费 {used_provider} 完成精读！")
        except Exception as gemini_exc:
            print(f"[WARN] Gemini 调用未通过，准备无缝切换至 DeepSeek 兜底: {gemini_exc}")

    if parsed is None:
        if not deepseek_key:
            raise RuntimeError("Gemini 调用失败且未配置备用的 DEEPSEEK_API_KEY。")
        print(f"[AI] 正在使用备用 DeepSeek 接口 ({deepseek_model})...")
        parsed, usage, used_provider = _call_deepseek(
            deepseek_key, deepseek_base, deepseek_model, system_prompt, user_prompt, temperature
        )
        print(f"[OK] 已使用 {used_provider} 完成精读！")

    report = _hydrate_report(
        parsed, id_map, len(batch), date_str, fetch_stats, usage, used_provider
    )
    return report, processed_ids


def _resolve_sources(ref_ids: Any, id_map: dict[int, RawItem]) -> list[dict[str, str]]:
    sources: list[dict[str, str]] = []
    seen_sources: set[str] = set()
    if isinstance(ref_ids, list):
        for rid in ref_ids:
            try:
                raw_item = id_map.get(int(rid))
            except Exception:
                raw_item = None
            if raw_item and raw_item.source_name not in seen_sources:
                seen_sources.add(raw_item.source_name)
                sources.append({"name": raw_item.source_name, "url": raw_item.url})
    return sources


def _hydrate_report(
    ai_json: dict[str, Any],
    id_map: dict[int, RawItem],
    batch_count: int,
    date_str: str,
    fetch_stats: dict,
    token_usage: dict,
    provider_label: str = "",
) -> dict[str, Any]:
    raw_sections = ai_json.get("sections", {}) or {}
    hydrated_sections: dict[str, list[dict]] = {k: [] for k in SECTION_KEYS}
    all_cards_flat: list[dict] = []
    total_curated = 0

    for sec_key in SECTION_KEYS:
        cards = raw_sections.get(sec_key, [])
        if not isinstance(cards, list):
            continue
        for card in cards:
            if not isinstance(card, dict) or not card.get("title"):
                continue
            sources = _resolve_sources(card.get("ref_ids", []), id_map)
            if not sources:
                continue

            importance = max(1, min(5, int(card.get("importance", 3))))
            highlights = [
                str(h).strip()
                for h in (card.get("highlights") or [])
                if str(h).strip()
            ][:4]

            hydrated_card = {
                "title": str(card["title"]).strip(),
                "tag": str(card.get("tag") or "精选动态").strip(),
                "importance": importance,
                "summary": str(card.get("summary") or "").strip(),
                "highlights": highlights,
                "sources": sources,
            }
            hydrated_sections[sec_key].append(hydrated_card)
            all_cards_flat.append(hydrated_card)
            total_curated += 1

    # 解析微信端专属 Top 3 速览
    hydrated_picks: list[dict] = []
    for pick in (ai_json.get("top_picks") or []):
        if not isinstance(pick, dict) or not pick.get("title"):
            continue
        sources = _resolve_sources(pick.get("ref_ids", []), id_map)
        if not sources:
            continue
        hydrated_picks.append(
            {
                "title": str(pick["title"]).strip(),
                "tag": str(pick.get("tag") or "重点推荐").strip(),
                "what": str(pick.get("what") or "").strip(),
                "why": str(pick.get("why") or "").strip(),
                "url": sources[0]["url"],
                "source_name": sources[0]["name"],
            }
        )
        if len(hydrated_picks) >= 3:
            break

    # 兜底：若模型未返回满 top_picks，按重要度自动补齐前 3 条
    if len(hydrated_picks) < min(3, len(all_cards_flat)):
        existing_urls = {p["url"] for p in hydrated_picks}
        for c in sorted(all_cards_flat, key=lambda x: x.get("importance", 3), reverse=True):
            u = c["sources"][0]["url"]
            if u in existing_urls:
                continue
            first_sentence = re.split(r"[。！？]", c.get("summary", ""))[0].strip()
            first_hl = (c.get("highlights") or ["值得进一步阅读详情"])[0]
            hydrated_picks.append(
                {
                    "title": c["title"],
                    "tag": c["tag"],
                    "what": first_sentence or c["title"],
                    "why": first_hl,
                    "url": u,
                    "source_name": c["sources"][0]["name"],
                }
            )
            existing_urls.add(u)
            if len(hydrated_picks) >= 3:
                break

    ai_filtered = int(ai_json.get("ai_filtered_noise_count", 0)) + int(
        fetch_stats.get("pre_filtered_ads", 0)
    )
    merged_dups = int(ai_json.get("merged_duplicates_count", 0))
    total_scanned = batch_count + int(fetch_stats.get("pre_filtered_ads", 0))

    return {
        "date": date_str,
        "generated_at": datetime.now().astimezone().isoformat(),
        "daily_pushed": False,
        "provider": provider_label,
        "headline": str(ai_json.get("headline") or f"{date_str} 科技与科研精选简报").strip(),
        "editor_note": str(
            ai_json.get("editor_note")
            or f"今日共核对处理 {total_scanned} 条未读资讯，过滤 {ai_filtered} 条广告与低相关内容，精选出 {total_curated} 条动态。"
        ).strip(),
        "source_status": fetch_stats.get("source_status", {}),
        "stats": {
            "raw_scanned": total_scanned,
            "ai_filtered_noise": ai_filtered,
            "merged_duplicates": merged_dups,
            "final_curated": total_curated,
            "prompt_tokens": token_usage.get("prompt_tokens", 0),
            "completion_tokens": token_usage.get("completion_tokens", 0),
        },
        "top_picks": hydrated_picks,
        "sections": hydrated_sections,
    }


def build_empty_report(date_str: str, fetch_stats: dict, watch_mode: bool = False) -> dict[str, Any]:
    """当没有任何未读候选时，如实反映信源核对状态（若部分信源抓取失败则明确告警，绝不假报平安）。"""
    src_status = fetch_stats.get("source_status", {})
    failed_names = src_status.get("failed_names") or []

    if failed_names:
        headline = f"今日暂无新增未读内容（注意：{len(failed_names)} 个信源未能成功核对）"
        editor_note = (
            f"⚠️ 今日以下信源读取失败，未能完成核对：{', '.join(failed_names)}。"
            "其余正常连接的信源在监控窗口内没有新增未读文章。"
        )
    else:
        headline = "暂无新增未读动态" if not watch_mode else "暂无新增重点通知"
        editor_note = (
            f"已成功核对全部 {src_status.get('total_ok', 0)} 个信源，过去时间窗口内没有新的未读内容。"
        )

    return {
        "date": date_str,
        "generated_at": datetime.now().astimezone().isoformat(),
        "daily_pushed": False,
        "provider": "rule-only",
        "headline": headline,
        "editor_note": editor_note,
        "source_status": src_status,
        "stats": {
            "raw_scanned": int(fetch_stats.get("raw_fetched", 0)),
            "ai_filtered_noise": int(fetch_stats.get("pre_filtered_ads", 0)),
            "merged_duplicates": 0,
            "final_curated": 0,
        },
        "top_picks": [],
        "sections": {k: [] for k in SECTION_KEYS},
    }
