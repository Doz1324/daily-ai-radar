# Daily AI Radar

每日归档保留两层内容。**全网速览**收录各源采集上限内经规则去广告的全部有效未读条目，包含 AI 未选中的文章。**AI 精读**从中按板块和信源轮询抽取最多 60 条，生成带原文链接的分类卡片。微信用一分钟展示信源在线数、Top 3、精选与速览总数，以及当日网页直达链接。信源异常或模型限流时会说明情况。

## 21 个启用源

| 板块 | 数量 | 来源 |
| --- | ---: | --- |
| 工具与 AI | 8 | 卡兹克 AIHOT 精选、量子位、新智元、少数派、阮一峰科技爱好者周刊、Hacker News 首页高赞（至少 80 分）、GitHub 每日热门开源、Product Hunt 今日新品 |
| 触觉传感与机器人 | 5 | arXiv 触觉传感与反馈、Nature 传感器与生物传感、IEEE Spectrum 机器人前沿、Hugging Face 每日热门论文、机器之心 |
| 竞赛与科研学习 | 3 | 中国机器人及人工智能大赛、阿里云天池 AI 竞赛、Datawhale 开源学习与 AI 竞赛 |
| 科技数码与商业 | 5 | 36氪·8点1氪早报、36氪 24小时热榜、差评君、极客公园、爱范儿 |

竞赛白天巡检读取表中三路竞赛源。两路 36氪仅提取文章页，机器人竞赛和天池分别提取赛事帖子、比赛入口。同一规范化链接在多个来源出现时，速览保留全部来源名。无发布日期的榜单保留空日期，另记首次发现时间。具体订阅地址、arXiv 关键词、正文链接匹配规则和六个备选源见 [配置](config.toml) 与 [方案第 2 节](docs/方案.md)。

## 本地运行

使用 Python 3.11 或以上版本及 `requirements.txt` 列出的依赖。在项目根目录运行以下命令。

```bash
python3 src/main.py --mode demo
python3 src/main.py --mode daily --no-notify
python3 src/main.py --mode notify-only
python3 src/main.py --mode watch --no-notify
python3 -m unittest discover -s tests -v
```

演示仅生成 `web/preview_data/` 下的 JSON、离线数据包和微信 Markdown 预览。日常数据在 `web/data/`。本地使用 `--dry-run` 可生成微信预览。配置 Gemini 或 DeepSeek 的 API Key 以启用精读；推送使用 `WXPUSHER_APP_TOKEN`、`WXPUSHER_UIDS`，本地直达链接使用 `SITE_BASE_URL`。工作流默认使用 Pages 部署返回的网站地址。

## 数据与发布

- 每条速览含稳定 ID、标题、原文、全部来源、首个来源、板块、发布日期、首次发现时间、120 字内的纯文本摘要和精选标记。单篇进入模型的摘要最多 350 字，单批最多输出 4,096 词元。
- 首次归档先写全量速览和信源状态，再调用模型。全部接口失败时设置 `curation_status=degraded`，保留速览。同日重跑合并来源、卡片及原文，重新计算精选标记和计数。已读保留 45 天，归档成功后才写入。
- 每日 JSON 位于 `web/data/archive/YYYY-MM-DD.json`。`search_index.json` 收录截至最新归档日的近 30 个日历日，以卡片稳定 ID 去重，保留最近日期。旧档缺少速览字段时仍可索引其精读卡片。
- 工作流从 `radar-data` 恢复状态，运行离线守卫及采集。本轮写入了归档才将数据推回该分支并部署 Pages。线上归档返回 HTTP 200 且内容吻合后才运行 `notify-only`。空巡检静默结束；有新增速览、正常精读且零精选时只更新网站。
- 日报发送前将 `push_status=pending` 推到 `radar-data`。微信受理后记录 `sent`，明确失败记录 `failed`，请求超时保留 `pending` 待人工核对。定时日报遇到 `sent` 或 `pending` 直接退出。巡检仅提醒本轮新增精选或降级情况，独立于日报锁。

## 每日 07:30 云端触发

在仓库 Pages 设置中选择 GitHub Actions。可用 Cloudflare Worker Cron 或支持自定义请求的定时服务，将时区设为 UTC，定时表达式设为 `30 23 * * *`（北京时间次日 07:30）。创建仅限本仓库、具有 Actions 读写权限的细粒度令牌，保存为定时服务的密钥。将请求设为下列 POST，替换仓库名和令牌变量。

```bash
curl --fail-with-body -X POST \
  -H "Accept: application/vnd.github+json" \
  -H "Authorization: Bearer $RADAR_DISPATCH_TOKEN" \
  -H "Content-Type: application/json" \
  "https://api.github.com/repos/OWNER/REPO/actions/workflows/daily-radar.yml/dispatches" \
  --data '{"ref":"main","inputs":{"mode":"daily","scheduled":true}}'
```

手动触发支持 `daily` 和 `watch`，布尔参数 `scheduled` 默认关闭。GitHub 原生北京时间 07:21、08:17 两轮与外部触发共用日报锁。外部定时控制请求发出时间，实际送达还包括采集、精读、上线校验和微信受理耗时。
