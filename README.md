# Daily AI Radar · 个人 AI 与科研自动化情报站

专为**缓解信息焦虑、过滤软广与算法噪音**设计的零成本个人自动化简报系统：
- **每天早上 08:00**：通过微信（WxPusher 零封号服务号）收到一张 **1 分钟极简早报卡片**。
- **随时点开深读**：点击微信卡片底部链接，直达你的 **GitHub Pages 专属情报网页**（零外部 CDN 依赖，手机微信内置浏览器秒开，支持四大分类筛选、搜索与本地星标收藏）。
- **四大定制板块**：
  1. 🛠️ **好用的新工具 & AI 实操**（AIhot、Hacker News 高赞、卡兹克等）
  2. 🦾 **触觉传感与反馈前沿**（直连 arXiv 自动抓取翻译视触觉、柔性电子皮肤、触觉反馈新论文 + 传感器公众号）
  3. 🏆 **竞赛动态与保研干货**（数模竞赛通知等，内置**严厉过滤保研岛卖课引流软广**规则）
  4. 🌐 **科技与数码大事**（36氪、差评君等多源同事件自动合并去重）

---

## 一、 本地快速体验（无需任何配置，10 秒看效果）

```bash
# 1. 生成演示简报数据与微信排版预览
python3 src/main.py --mode demo

# 2. 启动本地静态网页服务，浏览器打开 http://localhost:8080
python3 -m http.server -d web 8080
```

如果想在本地直接用你的 **DeepSeek API Key** 跑一次真实全网采集与 AI 精读（每天成本仅约 **2~3 分钱**）：

```bash
cp .env.example .env
# 编辑 .env 填入你的 DEEPSEEK_API_KEY=sk-xxxx
python3 src/main.py --mode daily --dry-run
```

---

## 二、 免费部署到 GitHub（关机也每天早上准时推微信）

### 第 1 步：花 2 分钟获取微信推送凭证 (WxPusher)
1. 打开 [WxPusher 管理后台](https://wxpusher.zjiecode.com/admin/)，用微信扫码登录。
2. 创建一个新应用（名字随意，如 `AI科研早报`），复制拿到的 **`APP_TOKEN`**（`AT_...` 开头）。
3. 在后台左侧点击「关注应用」，用你自己的手机微信扫二维码关注，在用户列表复制你的 **`UID`**（`UID_...` 开头）。

### 第 2 步：上传仓库并开启 GitHub Pages
1. 在 GitHub 新建一个仓库（例如命名为 `daily-ai-radar`，Public 仓库可免费使用 GitHub Pages 和 Actions）。
2. 将本项目代码推送上去。
3. 进入仓库 **Settings → Pages**，在 **Build and deployment → Source** 下拉框选择 **`GitHub Actions`**。

### 第 3 步：填入 GitHub Secrets 密钥
进入仓库 **Settings → Secrets and variables → Actions → New repository secret**，添加以下 4 项：

| Secret 名称 | 填写内容 |
| :--- | :--- |
| `DEEPSEEK_API_KEY` | 你的 DeepSeek API Key (`sk-...`) |
| `WXPUSHER_APP_TOKEN` | 第 1 步拿到的 `AT_xxx` |
| `WXPUSHER_UIDS` | 第 1 步拿到的 `UID_xxx` |
| `SITE_BASE_URL` | 你的网页地址：`https://<你的GitHub用户名>.github.io/daily-ai-radar` |

### 第 4 步：手动点一下测试！
进入仓库顶部的 **Actions → Daily AI Radar → Run workflow**，选择 `daily` 点击运行。约 1 分钟后你的微信就会收到第一份专属早报，点击底部即可打开你的个人情报网站！

---

## 三、 后续扩展信源（只需改 `config.toml`）

- **接入微信公众号（卡兹克 / 差评君 / 传感器号 / 数模号 / 保研岛）**：
  - 在 Hugging Face Spaces / Zeabur / Render 免费部署一个 [WeWe-RSS](https://github.com/cooderl/wewe-rss)，扫码订阅你想看的公众号。
  - 打开项目根目录的 `config.toml`，把对应公众号的 `url` 换成你的 WeWe-RSS `.atom` 链接，并将 `enabled = false` 改为 `enabled = true` 即可！
- **接入 X (Twitter) 精选博主白名单**：
  - 在 `config.toml` 的 `x_curated_builders` 中增删你想看的博主账号名（如 `karpathy`, `dotey` 等），在 Secrets 配置 `TWITTER_API_IO_KEY` 并将 `enabled` 设为 `true`，彻底告别手刷推荐时间线。
