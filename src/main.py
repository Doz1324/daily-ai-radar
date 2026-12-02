"""
Daily AI Radar 主控入口 (main.py)
用法示例：
  1. 生成演示数据预览网页与微信卡片（无需任何 API Key）：
     python3 src/main.py --mode demo
  2. 运行每日全量早报（读取 .env 或环境变量中的 DEEPSEEK_API_KEY）：
     python3 src/main.py --mode daily
  3. 运行白天重点竞赛巡检（仅命中高优新动态才发微信）：
     python3 src/main.py --mode watch
"""

from __future__ import annotations

import argparse
import os
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

# 确保从任意工作目录调用都能正确导入同目录模块
SRC_DIR = Path(__file__).resolve().parent
ROOT_DIR = SRC_DIR.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from collectors import fetch_all_sources
from notifier import send_wechat_notification
from processor import curate_with_llm
from state import StateManager


def load_dotenv_file(env_path: Path) -> None:
    """轻量读取本地 .env 文件，无需额外安装 python-dotenv。"""
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def build_demo_report(date_str: str) -> dict:
    """生成贴合【触觉传感与反馈 + AI好工具 + 大二竞赛保研 + 科技动态】的真实感演示简报。"""
    return {
        "date": date_str,
        "generated_at": datetime.now().astimezone().isoformat(),
        "headline": "新型高分辨率视触觉电子皮肤方案发布；美赛 MCM/ICM 备赛工具链与 AI 文献精读流汇总",
        "editor_note": "今日已为你自动扫读 56 篇多源内容，拦截了保研岛等 13 篇卖课引流软广与重复通稿。重点推荐 2 篇触觉传感与反馈新论文、3 个能直接提效科研写作的 AI 工具，以及美赛备赛节点提醒。",
        "stats": {
            "raw_scanned": 56,
            "ai_filtered_noise": 13,
            "merged_duplicates": 11,
            "final_curated": 9,
            "estimated_saved_minutes": 45,
        },
        "sections": {
            "competitions_and_baoyan": [
                {
                    "title": "美国大学生数学建模竞赛 (MCM/ICM) 报名与大二组队备赛关键节点梳理",
                    "tag": "数模竞赛",
                    "importance": 5,
                    "summary": "针对大二攒保研竞赛分阶段，美赛（通常寒假期间开赛）与次年9月高教社杯国赛是性价比最高的两大赛事。建议大二上学期提前固定『编程+建模+英文LaTeX论文』三人分工并跑通2套真题。",
                    "highlights": [
                        "关键节点：提前确认本校教务/数模协会统一报名截止时间与美赛缴费通道",
                        "分工建议：工科背景可主攻机理建模/Python仿真可视化，搭配 LaTeX 自动化排版模板",
                        "保研加分参考：多数高校工科院系对国赛省一/国二及以上、美赛 M/F 奖认可度最高",
                    ],
                    "sources": [
                        {"name": "全国大学生数学建模竞赛官网", "url": "https://www.mcm.edu.cn/"},
                        {"name": "COMAP 美赛官网", "url": "https://www.contest.comap.com/undergraduate/contests/"},
                    ],
                },
                {
                    "title": "工科低年级本科生进课题组后：如何把实验室传感器项目转化为大创/挑战杯与论文产出",
                    "tag": "科研竞赛规划",
                    "importance": 4,
                    "summary": "已剔除机构卖课广告，提炼纯经验：大二进触觉传感实验室切忌只做纯打杂测试，建议围绕课题组现有传感器硬件做一个独立的『小闭环应用验证』（如灵巧手滑移检测或纹理识别Demo），可一鱼多吃申报大创与挑战杯。",
                    "highlights": [
                        "核心策略：硬件复现 + 数据集采集 + 轻量神经网络分类是最易出可视成果的路径",
                        "时间线：大二春申报大创项目 → 大二暑期打磨实物原型 → 大三前形成二作/一作论文或专利",
                    ],
                    "sources": [
                        {"name": "工科保研经验精选", "url": "https://www.mcm.edu.cn/"}
                    ],
                },
            ],
            "tools_and_ai": [
                {
                    "title": "PDFMathTranslate 2.0：完整保留双栏排版、公式与图表位置的开源学术论文翻译神器",
                    "tag": "科研好工具",
                    "importance": 5,
                    "summary": "读 arXiv 触觉传感器硬件与控制论文时，传统网页翻译常把公式和双栏结构撞碎。该开源工具直接支持接入你现有的 DeepSeek API Key，一键生成中英对照双栏 PDF，读文献效率翻倍。",
                    "highlights": [
                        "解决痛点：100% 保留 LaTeX 数学公式、传感器结构图注与参考文献跳转",
                        "核心用法：`pip install pdf2zh` 后填入 DeepSeek Key 即可命令行或本地 Web 拖拽翻译",
                        "成本极低：翻译一篇 12 页 IEEE Robotics 论文仅耗费约 1~2 分钱 DeepSeek 额度",
                    ],
                    "sources": [
                        {"name": "AIhot 热门榜", "url": "https://github.com/Byaidu/PDFMathTranslate"},
                        {"name": "数字生命卡兹克", "url": "https://aihot.today"},
                    ],
                },
                {
                    "title": "NotebookLM 音频概览与多文献交叉对比技巧：30 分钟吃透一个细分传感器方向综述",
                    "tag": "学习方法论",
                    "importance": 5,
                    "summary": "把课题组近期必读的 15 篇视触觉传感器（Visuotactile）经典与最新 PDF 一次性拖进 NotebookLM，让其按『弹性体材料、光学光路设计、标定方法、空间分辨率、帧率』直接拉出横向对比矩阵表，零幻觉可溯源。",
                    "highlights": [
                        "核心技巧：提问时要求每个结论必须附带原文段落引用编号，写开题报告与文献综述极稳",
                        "免费额度：Google 账号直接免费可用，单个笔记本支持上传 50 份长文档",
                    ],
                    "sources": [
                        {"name": "Hacker News 高赞 AI 与工具", "url": "https://notebooklm.google.com/"}
                    ],
                },
                {
                    "title": "MarkItDown (微软开源)：一行命令把 PPT、Word、Excel 与网页统一转为干净 Markdown 喂给大模型",
                    "tag": "效率开源库",
                    "importance": 4,
                    "summary": "整理课堂课件复习或处理比赛赛题附件时，用微软开源的 MarkItDown 可瞬间把复杂 Office 文档转成结构化文本，方便直接发给 AI 总结知识点或生成复习闪卡。",
                    "highlights": [
                        "解决痛点：消除直接上传大体积 PPTX/DOCX 导致的解析乱码与 Token 浪费",
                        "核心用法：开源免费，支持 Python 库调用与 CLI 批处理",
                    ],
                    "sources": [
                        {"name": "Hacker News 高赞 AI 与工具", "url": "https://github.com/microsoft/markitdown"}
                    ],
                },
            ],
            "tactile_research": [
                {
                    "title": "薄型广角视触觉传感器新架构：在不损失三维力场解耦精度下将指尖厚度压缩 45%",
                    "tag": "视触觉传感器",
                    "importance": 5,
                    "summary": "针对传统 GelSight 类视触觉传感器因镜头焦距与照明光路导致体积偏厚、难以塞入多指灵巧手指尖的痛点，研究者提出微透镜阵列结合侧向导光弹性体结构，同步实现亚毫米纹理重构与三轴切向滑移力估计。",
                    "highlights": [
                        "传感方案：微纳散射标记层 + 超薄广角成像模块 + 物理先验辅助深度网络标定",
                        "关键指标：法向力分辨率达 0.02 N，厚度小于 9 mm，支持 60 Hz 实时滑移反馈闭环",
                        "课题组启发：其侧向均匀混光结构与低成本硅胶浇筑工艺非常适合实验室快速复现验证",
                    ],
                    "sources": [
                        {"name": "arXiv 触觉传感与反馈前沿", "url": "https://arxiv.org/list/cs.RO/recent"}
                    ],
                },
                {
                    "title": "面向穿戴式遥操作的双模态力-电触觉反馈指套：兼顾高频纹理振动与静态按压刚度感知",
                    "tag": "触觉反馈 Haptics",
                    "importance": 5,
                    "summary": "单一振动马达只能模拟接触瞬间而缺乏持续刚度感。该工作将微流道气动软致动器（提供低频连续压力）与电触觉电极阵列（模拟高频表面粗糙度）集成在 4.2g 柔性指套上，大幅提升机器人遥操作抓取易碎物成功率。",
                    "highlights": [
                        "反馈原理：低频气动形变渲染物体软硬程度 + 局部电刺激高频调制模拟滑动摩擦纹理",
                        "实验验证：在盲抓鸡蛋与捏持薄纸片遥操作任务中，峰值过载力相比纯视觉反馈下降 52%",
                        "课题组启发：『传感端采多模态特征 → 反馈端高低频通道解耦渲染』的闭环实验设计极具参考性",
                    ],
                    "sources": [
                        {"name": "arXiv 触觉传感与反馈前沿", "url": "https://arxiv.org/list/cs.RO/recent"}
                    ],
                },
            ],
            "tech_news": [
                {
                    "title": "开源大模型推理成本再降：多家云厂商与模型团队推出原生上下文缓存与轻量工具调用更新",
                    "tag": "AI 行业动态",
                    "importance": 3,
                    "summary": "综合 36氪、AIhot 多方报道：新一代混合专家（MoE）模型进一步压低长文本 API 单价，配合硬盘级 Prompt Cache 机制，个人开发者构建日常自动化 Agent 与垂直科研助手的月均开销已降至几元人民币级别。",
                    "highlights": [
                        "核心事实：固定 System Prompt 重复调用自动命中缓存，输入费率最高直降 80%",
                        "行业影响：个人工作流从『手动复制粘贴问网页版』全面转向『后台定时自动化管线』",
                    ],
                    "sources": [
                        {"name": "36氪快讯与深度", "url": "https://36kr.com"},
                        {"name": "AIhot 热门榜", "url": "https://aihot.today"},
                    ],
                },
                {
                    "title": "具身智能灵巧手供应链升温：多自由度驱控一体模组与柔性触觉阵列成硬件迭代焦点",
                    "tag": "具身智能硬件",
                    "importance": 4,
                    "summary": "多家机器人本体与传感器初创企业近期密集展示新一代高自由度灵巧手方案，行业共识正从单纯拼关节自由度转向『指尖+手掌全覆盖高耐用触觉阵列』与抗疲劳寿命指标。",
                    "highlights": [
                        "核心事实：磁电式、压阻式与视触觉三条技术路线在工业装配与精细操作场景加速分化",
                        "行业影响：直接利好触觉传感与力控反馈方向的高校课题组产学研合作与未来深造就业空间",
                    ],
                    "sources": [
                        {"name": "36氪快讯与深度", "url": "https://36kr.com"}
                    ],
                },
            ],
        },
        "watch_alerts": [],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Daily AI Radar - 个人科技与科研自动化情报站")
    parser.add_argument(
        "--mode",
        choices=["daily", "watch", "demo", "push-only"],
        default="daily",
        help="运行模式：daily(每日全量早报) | watch(白天重点竞赛巡检) | demo(生成本地演示数据) | push-only(直接推送今日已生成归档到微信)",
    )
    parser.add_argument(
        "--config",
        default=str(ROOT_DIR / "config.toml"),
        help="配置文件路径 (默认: config.toml)",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=None,
        help="覆盖回溯小时数",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅生成网页数据与预览，不实际调用微信推送",
    )
    args = parser.parse_args()

    load_dotenv_file(ROOT_DIR / ".env")

    cfg_path = Path(args.config)
    with cfg_path.open("rb") as f:
        config = tomllib.load(f)

    site_cfg = config.get("site", {})
    tz_name = site_cfg.get("timezone", "Asia/Shanghai")
    now_local = datetime.now(ZoneInfo(tz_name))
    date_str = now_local.strftime("%Y-%m-%d")

    data_dir = ROOT_DIR / "web" / "data"
    state = StateManager(data_dir=data_dir, retention_days=14)

    if args.mode == "demo":
        print(f"[DEMO] 正在生成 {date_str} 定制演示简报与微信预览...")
        report = build_demo_report(date_str)
        out_path = state.save_daily_report(date_str, report, site_cfg, append_watch=False)
        send_wechat_notification(report, preview_dir=data_dir, watch_mode=False, dry_run=True)
        print(f"[DONE] 演示数据已写入: {out_path}")
        return 0

    if args.mode == "push-only":
        import json
        archive_file = data_dir / "archive" / f"{date_str}.json"
        if not archive_file.exists():
            raise RuntimeError(f"未找到今日归档文件: {archive_file}，请先运行 --mode daily")
        report = json.loads(archive_file.read_text(encoding="utf-8"))
        send_wechat_notification(report, preview_dir=data_dir, watch_mode=False, dry_run=args.dry_run)
        return 0

    watch_only = args.mode == "watch"
    mode_label = "重点巡检 (watch)" if watch_only else "每日早报 (daily)"
    print(f"[START] {date_str} 开始执行 {mode_label}...")

    items, fetch_stats = fetch_all_sources(
        config=config,
        state_is_seen_fn=state.is_seen,
        watch_only=watch_only,
        override_hours=args.hours,
    )
    print(f"[INFO] 采集汇总：共发现 {len(items)} 条未读候选内容。")

    if not items:
        if watch_only:
            print("[QUIET] 重点巡检无新增内容，保持静默不打扰。")
            return 0
        existing_archive = data_dir / "archive" / f"{date_str}.json"
        if existing_archive.exists():
            print(f"[INFO] {date_str} 已有简报归档且暂无新增未读内容，保留现有简报不覆盖。")
            return 0
        report = {
            "date": date_str,
            "generated_at": now_local.isoformat(),
            "headline": "过去 24 小时暂无新增未读动态",
            "editor_note": "订阅源暂无未读更新，今天不用看新闻，专心科研或休息吧！",
            "stats": {
                "raw_scanned": fetch_stats.get("raw_fetched", 0),
                "ai_filtered_noise": fetch_stats.get("pre_filtered_ads", 0),
                "merged_duplicates": 0,
                "final_curated": 0,
                "estimated_saved_minutes": 5,
            },
            "sections": {
                "competitions_and_baoyan": [],
                "tools_and_ai": [],
                "tactile_research": [],
                "tech_news": [],
            },
            "watch_alerts": [],
        }
        state.save_daily_report(date_str, report, site_cfg, append_watch=False)
        return 0

    print("[AI] 正在调用 DeepSeek 进行去软广、同事件合并与分板块精读...")
    report = curate_with_llm(
        items=items,
        config=config,
        date_str=date_str,
        fetch_stats=fetch_stats,
        watch_mode=watch_only,
    )

    curated_count = report.get("stats", {}).get("final_curated", 0)
    print(f"[AI] 精读完成：提炼出 {curated_count} 条精华内容。")

    # 标记本次已扫描过的所有条目为已读（含被判定为广告的条目，防止下次重复耗费 Token）
    state.mark_seen([it.id for it in items], now=now_local)
    state.save_seen(now=now_local)

    if watch_only and curated_count == 0:
        print("[QUIET] 新增内容经 AI 鉴别均为低优/广告噪音，不发送单推打扰。")
        return 0

    out_path = state.save_daily_report(
        date_str=date_str,
        report=report,
        site_cfg=site_cfg,
        append_watch=watch_only,
    )
    print(f"[OK] 简报归档已保存: {out_path}")

    send_wechat_notification(
        report=report,
        preview_dir=data_dir,
        watch_mode=watch_only,
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
