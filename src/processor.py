"""
AI 主编大脑模块 (Processor)
支持双引擎自动降级策略（优先白嫖免费额度，零中断兜底）：
  1. 优先使用免费 Gemini API（同时兼容 AI Studio Key 与 AQ. 开头的 Vertex Express Key）
  2. 若 Gemini 免费额度耗尽或不可用，自动无缝切换至 DeepSeek API（若填错模型名如 deepseek-flash 自动修正为官方 deepseek-chat）
功能：
  - 严厉剔除保研卖课软广、公众号尾部商业推广、X 政治/恶搞水帖
  - 跨平台同事件合并去重（用数字编号 ref_ids 映射原始链接，零幻觉、省输出 Token）
  - 分四大板块（竞赛与保研 / 好工具与AI / 触觉传感与反馈 / 科技大事）定制提炼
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
    """当单次抓取条数较多时，按四大板块均衡采样，确保触觉传感与竞赛条目绝不被泛科技新闻挤掉。"""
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
    """
    调用 Google Gemini REST 接口（兼容 AIza... 标准 Key 与 AQ... Vertex Express Key）。
    返回: (parsed_json, usage_dict, provider_label)
    """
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

    # AQ. 开头通常是 Google Cloud Vertex AI Express Key，优先尝试 aiplatform 端点再试 generativelanguage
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
    """
    调用 DeepSeek (或兼容 OpenAI 接口)。
    注意：DeepSeek 官方模型名为 deepseek-chat (V3)，若用户填了 deepseek-flash 会先尝试并在报不存在时自动纠正为 deepseek-chat。
    """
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
) -> dict[str, Any]:
    """按「Gemini 免费优先 → DeepSeek 自动兜底」策略完成去噪、合并与分板块精读。"""
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip() or "gemini-2.5-flash"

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

    profile_cfg = config.get("profile", {})
    reader_bio = profile_cfg.get("reader_bio", "").strip()
    noise_rules = profile_cfg.get("noise_filter_rules", "").strip()

    batch = _select_balanced_batch(items, max_total=60)
    if not batch:
        return _empty_report(date_str, fetch_stats, watch_mode)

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
        "当前为【白天重点竞赛/通知巡检模式 (watch_mode=true)】：只保留真正具有时效性或高价值的学科竞赛报名/赛题通知、核心科研干货；如果全都是普通水文或卖课广告，允许返回空数组！"
        if watch_mode
        else "当前为【每日全景早报模式】：请将筛选合并后的精华内容分配到对应的 4 个板块中（某板块今日若确实无匹配高质量内容，可返回空数组 `[]`，宁缺毋滥）。"
    )

    system_prompt = f"""你是一位顶级的个人 AI 科技与科研情报主编。你的任务是帮读者精读今日多渠道抓取的资讯，彻底解决信息焦虑与无效刷屏。

【读者画像与核心关注】
{reader_bio}

{noise_rules}

【编排与合并准则】
1. {mode_instruction}
2. 跨源同事件合并：若多条输入讲的是同一件事/同一个新工具/同一个新模型，必须合并为 1 个条目，并在 `ref_ids` 中填入所有相关输入的编号（例如 `[2, 7]`）。
3. 英文内容本地化：对于 arXiv 英文论文或 Hacker News 英文工具贴，标题和总结一律翻译提炼为自然、准确、易懂的中文（保留专有名词如 GelSight, Claude, MEMS 等）。
4. 价值星级 `importance`（整数 1~5）：
   - 5星：强烈建议点开实操的好工具 / 高度契合触觉传感与反馈的核心突破 / 重要竞赛报名与赛题通知
   - 4星：质量很高的技术干货、方法论或重要行业拐点
   - 3星：了解核心结论即可，无需花时间点开原文
5. 每个条目的 `highlights` 给出 2~3 条结构化短要点：
   - `tools_and_ai`：写明「解决痛点」「核心用法/亮点」
   - `tactile_research`：写明「传感/反馈方案」「核心创新点/指标」「课题组启发」
   - `competitions_and_baoyan`：写明「比赛/经验类型」「关键时间或核心建议」
   - `tech_news`：写明「核心事实」「行业影响」

请严格输出合法的 JSON 对象（不要包含任何额外解释），格式如下：
{{
  "headline": "25字以内概括今日最值得关注的1~2个焦点",
  "editor_note": "2句话温和清晰的今日导读（告诉读者今天重点看哪条、帮他省下了多少无效阅读时间）",
  "ai_filtered_noise_count": 0,
  "merged_duplicates_count": 0,
  "sections": {{
    "competitions_and_baoyan": [
      {{
        "title": "中文精炼标题",
        "tag": "数模竞赛 | 科研规划 | 备赛干货 等4~6字标签",
        "importance": 5,
        "summary": "2~3句话直接讲透核心结论，让读者不点原文也能吸收90%价值。",
        "highlights": ["要点1", "要点2"],
        "ref_ids": [1]
      }}
    ],
    "tools_and_ai": [],
    "tactile_research": [],
    "tech_news": []
  }}
}}"""

    user_prompt = (
        f"日期：{date_str}\n"
        f"以下是今日新采集到的 {len(batch)} 条原始候选内容，请完成去广告降噪、同事件合并与分板块精读：\n\n"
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

    return _hydrate_report(
        parsed, id_map, len(batch), date_str, fetch_stats, usage, used_provider
    )


def _hydrate_report(
    ai_json: dict[str, Any],
    id_map: dict[int, RawItem],
    batch_count: int,
    date_str: str,
    fetch_stats: dict,
    token_usage: dict,
    provider_label: str = "",
) -> dict[str, Any]:
    """将 ref_ids 还原为真实准确的原文 URL 与来源名称，生成标准日报 JSON。"""
    raw_sections = ai_json.get("sections", {}) or {}
    hydrated_sections: dict[str, list[dict]] = {k: [] for k in SECTION_KEYS}
    total_curated = 0

    for sec_key in SECTION_KEYS:
        cards = raw_sections.get(sec_key, [])
        if not isinstance(cards, list):
            continue
        for card in cards:
            if not isinstance(card, dict) or not card.get("title"):
                continue
            ref_ids = card.get("ref_ids", [])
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

            if not sources:
                continue

            importance = max(1, min(5, int(card.get("importance", 3))))
            highlights = [
                str(h).strip()
                for h in (card.get("highlights") or [])
                if str(h).strip()
            ][:4]

            hydrated_sections[sec_key].append(
                {
                    "title": str(card["title"]).strip(),
                    "tag": str(card.get("tag") or "精选动态").strip(),
                    "importance": importance,
                    "summary": str(card.get("summary") or "").strip(),
                    "highlights": highlights,
                    "sources": sources,
                }
            )
            total_curated += 1

    ai_filtered = int(ai_json.get("ai_filtered_noise_count", 0)) + int(
        fetch_stats.get("pre_filtered_ads", 0)
    )
    merged_dups = int(ai_json.get("merged_duplicates_count", 0))
    total_scanned = batch_count + int(fetch_stats.get("pre_filtered_ads", 0))
    saved_minutes = max(5, round(total_scanned * 1.2))

    return {
        "date": date_str,
        "generated_at": datetime.now().astimezone().isoformat(),
        "provider": provider_label,
        "headline": str(ai_json.get("headline") or f"{date_str} 科技与科研精选简报").strip(),
        "editor_note": str(
            ai_json.get("editor_note")
            or f"今日共扫描 {total_scanned} 条资讯，已为你过滤软广与重复报道，提炼出 {total_curated} 条高价值动态。"
        ).strip(),
        "stats": {
            "raw_scanned": total_scanned,
            "ai_filtered_noise": ai_filtered,
            "merged_duplicates": merged_dups,
            "final_curated": total_curated,
            "estimated_saved_minutes": saved_minutes,
            "prompt_tokens": token_usage.get("prompt_tokens", 0),
            "completion_tokens": token_usage.get("completion_tokens", 0),
        },
        "sections": hydrated_sections,
        "watch_alerts": [],
    }


def _empty_report(date_str: str, fetch_stats: dict, watch_mode: bool) -> dict[str, Any]:
    return {
        "date": date_str,
        "generated_at": datetime.now().astimezone().isoformat(),
        "headline": "暂无新增未读动态" if not watch_mode else "暂无新增重点通知",
        "editor_note": "过去时间窗口内各订阅源没有新的未读内容，去安心推进科研或休息吧！",
        "stats": {
            "raw_scanned": int(fetch_stats.get("raw_fetched", 0)),
            "ai_filtered_noise": int(fetch_stats.get("pre_filtered_ads", 0)),
            "merged_duplicates": 0,
            "final_curated": 0,
            "estimated_saved_minutes": 5,
        },
        "sections": {k: [] for k in SECTION_KEYS},
        "watch_alerts": [],
    }
