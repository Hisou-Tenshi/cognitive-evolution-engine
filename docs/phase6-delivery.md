# Phase 6 交付说明：远端仓库、自动化与 Horizons 发布

> 更新：2026-12-24。Phase 6 的仓库、工作流、站点与 Worker 代码已经落地，**托管 Actions 完整真实 Dry Run 已成功**（run `51582827915`）；**云端的 Cloudflare Worker 尚未部署**，所以定时触发与线上 GitHub OAuth 反馈还没有端到端运行过。本文只把已实际验证的部分标为完成。

## 1. 当前状态

| 项目 | 状态 | 证据 / 位置 |
| --- | --- | --- |
| 公开代码仓 | 已创建并推送 | `Hisou-Tenshi/cognitive-evolution-engine` |
| 私有状态仓 | 已创建并推送 | `Hisou-Tenshi/cognitive-evolution-engine-state` |
| Pages 空壳站点 | 已推送并已通过 API 校验 | `Hisou-Tenshi/Hisou-Tenshi.github.io` 的 `horizons/`；访问 <https://hisoutenshi.uk/horizons/> |
| Actions：daily-run | 已提交；托管真实 Dry Run 成功（未发布） | `.github/workflows/daily-run.yml`；run `51582827915` |
| Actions：feedback | 已提交，仅 owner 事件可入库 | `.github/workflows/feedback.yml` |
| GitHub Actions Secrets | 12 项已写入；其中 2 项是临时全权限令牌的复用 | 见第 5 节，必须替换 |
| Cloudflare Worker | 代码完成，64 项本地测试通过，本地 workerd 启动与接口冒烟通过，Wrangler 部署 dry-run 通过，**未部署** | `cloudflare/`；当前环境未登录且没有 Cloudflare 部署凭据 |
| 定时 cron | **未生效**（等 Worker 部署） | `cloudflare/wrangler.toml`：`0 20 * * *` |
| 线上 OAuth / 反馈入库 | **未端到端验证**（等 Worker 与 OAuth App 配置） | 见第 6 节 |

公开代码仓只包含源码、配置与初始空 `data/`；私有状态不进入公开仓，生成的站点与公开文章数据只提交到 Pages 仓的 `horizons/` 子目录。原本存在于 Pages 仓根目录的个人主页、`CNAME`、其它目录均未改动。

## 2. 自动化链路

### 每日流水线

```text
Cloudflare Cron（UTC 20:00 = 北京时间次日 04:00）
  → Worker POST /repos/Hisou-Tenshi/cognitive-evolution-engine/dispatches
    {event_type: "daily-run", client_payload: {source: "cloudflare-cron", dry_run: false, live_llm: true, scheduled_for}}
  → GitHub Actions daily-run.yml
    checkout 代码（只读）→ checkout Pages（隔离 runner temp）→ checkout 私有状态（隔离 runner temp）
    → prepare_public_root.py 用 Pages 上现有公开数据 + 初始空结构组装隔离 public root
    → cognitive-engine run（真实接口；只有 workflow 显式 --no-dry-run 才写隔离 public root）
    → 非 Dry Run 时 publish_horizons.py 原子换入 Pages/horizons/ 并推送
    → always：sync_private_state.py 把私有运行状态 commit 并推回私有状态仓
```

- 手动 `workflow_dispatch` 默认 `dry_run=true`、`live_llm=true`：调用真实 LLM / Embedding / 搜索，但只产私有 Dry Run 预览与私有状态，不写 Pages。
- `repository_dispatch: daily-run` 的载荷缺省按 **Dry Run** 处理；只有明确 `dry_run=false` 才正式发布。手动取消勾选 `dry_run` 才是正式发布。
- `daily-run.yml` **没有** `schedule` 触发器；定时只由 Cloudflare Worker 负责。
- Pages 发布脚本只 `git add -A -- horizons` 并只提交 `horizons/`；带原子换目录、日志恢复与冲突重试。公开仓的 `data/` 不接收远端运行结果。

### 反馈

```text
Horizons 关于页社区面板（community.js）
  → GitHub OAuth 登录（Worker 处理，仅允许 Hisou-Tenshi）
  → 浏览器 POST /api/feedback（同源白名单 + HttpOnly 会话 Cookie）
  → Worker 再次校验 FeedbackSubmission，调用 repository_dispatch: feedback-submitted
    {github_login, submission, submitted_by, submitted_at}
  → GitHub Actions feedback.yml（校验 github.actor 与载荷 github_login）
  → runner 内 cognitive-engine feedback submit --source web_export
  → 写私有状态仓并推送；不改 Pages，不向日志打印答案
```

- 未配置 Worker 时，关于页仍保留本地导出 / 复制的反馈方式，社区面板不显示。
- OAuth 只读取 GitHub 用户资料，access token 不写入浏览器、不落盘；浏览器会话是 HMAC-SHA256 签名的 HttpOnly Cookie。
- 反馈入口是「关于」页的反馈面板；纯前端负责导出/回传，入库与判分由 Actions 完成。

## 3. Horizons 页面设计

- 在 `/horizons/` 子路径整体重做，从 0 设计，不复用个人主页样式，也不保留旧临时视觉（旧模板/旧 CSS/JS 已被替换）。
- 设计语言：「地平线观测档案」——暖纸 / 墨色 / 朱砂强调色、零圆角、细分隔线、衬线大标题与等宽档案索引；深色模式自动切换为墨底纸字与珊瑚色强调。首页、文章页（目录/阅读进度/自测/来源/相关推荐）、档案筛选、学科地图、知识索引、关于页与 404 均统一到这套语言。
- 保留 Phase 5 功能：本地筛选/自测/把握度、四态反馈、反馈导出、复制、KaTeX 离线公式、静态内部链接与隐私门禁。
- 已用无头 Chrome 检查 1440px 桌面与 390px 真实设备模拟视口（首页 / 文章页）：无横向溢出。

## 4. 验证记录

- Python：`.venv/bin/python -m pytest -q` → **135 passed**（2026-12-24，离线 Mock 测试，不调用付费接口）。
- Worker：`cd cloudflare && node --check src/index.js && node --test` → **64 tests / 64 pass**（纯 Node 无依赖，mock fetch）。
- **Worker 本地 workerd 实际启动验收**（bundled Node `v24.22.3`、Wrangler `4.176.2`、`wrangler dev --local --test-scheduled`，临时假凭据、不接触 GitHub）：`/healthz` 200；`/api/auth/login` 302 到真实 GitHub authorize 模板并下发 `HttpOnly; Secure; SameSite=None` state cookie，`return_to` 只有页内路径、外域被忽略；伪造 state 的 callback 302 `auth_error=state_mismatch` 且不发网络请求；匿名反馈 401；允许源 CORS 预检 204；本地 `/__scheduled?cron=0+20+*+*+*` 返回 200 并按设计记录假 token 的 401 `dispatch_failed`，没有触发真实 Actions。该冒烟发现并修复了真实部署阻断：Worker 入口原先导出 6 个字符串/数值常量，Node 单测不报错但 workerd 启动报 `Incorrect type for map entry 'MAX_DISPATCH_BYTES'`。常量已移到 `cloudflare/src/constants.js`，新增“入口只导出可调用 handler”的回归测试。`wrangler deploy --dry-run --outdir /tmp/cee-worker-dist` 也成功（bundle 44.26 KiB / gzip 10.84 KiB）；这只是打包验证，不是云端部署。
- **托管完整真实 Dry Run 成功**：GitHub Actions [run `51582827915`](https://github.com/Hisou-Tenshi/cognitive-evolution-engine/actions/runs/51582827915)（commit `00a23fb`，`workflow_dispatch`，`dry_run=true, live_llm=true`，17m50s）。私有状态 run `20261224T121539Z-1d337c`：`status=completed, current_stage=publish, revision_count=2, dry_run=true, error_summary=null`；20 次 LLM 调用、276,503 Token（上限 30 / 400,000）；分配：explorer_hints 1、explorer_candidates 1、value_assess 2、dedup_judge 2、zpd 3、learning_plan 1、research_plan 1、research_synthesize 1、writer 3、reviewer 3、knowledge_updater 2。选中文 `20261224-interstellar-ice-quantum-tunneling`；`publish` 按 Dry Run 跳过。公开代码仓 `git_status` 与私有 checkout `private_git_status` 都是 `committed=false, pushed=false`，Pages 仓 HEAD 未变；运行状态已提交并推回私有仓 `6dd72c6`。托管验收中修复的四次真实模型问题：忽略文章级 ZPD 额外键并让候选级失败降级、写入外层契约失败原因更清晰、为 reviewer 保留第 4 次修复余量、规范化 `ResearchDossier` 的 `text→statement` 与超额列表尾部并给合成留 4 次上限（explorer_hints 相应由 3 调为 2，阶段上限之和仍 30）。
- 空数据站点构建：`cognitive-engine build-site --public-data-dir data --output-dir <tmp>` → 18 页，`broken_links: []`。
- Pages 发布：空壳 91 个文件提交并推送至 Pages 仓 `horizons/`，保留旧主页根目录；Pages build API 返回 `status=built`；线上首页、关于页与静态资源返回 200（首次请求恰逢 Pages 构建时曾被 Cloudflare 缓存一条 404，缓存过期后已恢复）。
- **未验证**：`wrangler deploy --dry-run`、真实 `wrangler deploy`、线上 cron、真实 OAuth 回调、真实反馈入库（受当前环境缺少 Cloudflare 凭据与 npm 网络限制）。

## 5. 需要用户创建 / 替换的 GitHub 密钥

公开代码仓的 12 项 Actions Secrets 已经写好，不需要重新创建业务模型密钥。必须处理的是当前临时复用的两项：

| Secret | 建议权限 / 创建方式 | 现状 |
| --- | --- | --- |
| `PAGES_REPO_TOKEN` | 新 fine-grained PAT，仅选 `Hisou-Tenshi/Hisou-Tenshi.github.io`；Repository permissions：**Contents: Read and write**（Metadata: Read-only 自动附带） | 目前临时等于 7 天全权限 `FULL_TOKEN_TEMP`，请创建后 `gh secret set PAGES_REPO_TOKEN -R Hisou-Tenshi/cognitive-evolution-engine` 替换 |
| `PRIVATE_STATE_REPO_TOKEN` | 新 fine-grained PAT，仅选 `Hisou-Tenshi/cognitive-evolution-engine-state`；**Contents: Read and write**（Metadata: Read-only 自动附带） | 同上，使用 `gh secret set PRIVATE_STATE_REPO_TOKEN ...` 替换 |

已配置但非临时复用的 Actions Secrets（仅供核对；不要贴近日志或提交到仓库）：

- 模型/检索：`LLM_PROVIDER`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_API_KEY`、`EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_DIM`、`EMBEDDING_SEND_DIMENSIONS`、`EMBEDDING_API_KEY`、`TAVILY_API_KEY`。
- 另外用于隔离仓库 checkout / push 的：`PAGES_REPO_TOKEN`、`PRIVATE_STATE_REPO_TOKEN`（见上）。

建议：两个 fine-grained PAT 创建并替换后，在 GitHub 设置里**立即撤销 / 删除临时 FULL_TOKEN_TEMP**；如果该令牌已经公开或写入过任何日志，请优先撤销。GitHub OAuth App、Worker 密钥不属于 Actions Secrets，见下节。

## 6. Cloudflare Worker 部署与启用反馈

### 6.1 需要创建 / 配置的密钥

Cloudflare Worker 密钥（用 `wrangler secret put <NAME>` 或 Cloudflare Dashboard，不写进 git）：

| Secret | 说明 |
| --- | --- |
| `GITHUB_DISPATCH_TOKEN` | **新建** fine-grained PAT，仅选 `Hisou-Tenshi/cognitive-evolution-engine`；**Contents: Read and write**（`repository_dispatch` 需要）。不要用全权限临时令牌；不需要 Pages / 私有状态权限 |
| `GITHUB_OAUTH_CLIENT_ID` | 新建 GitHub OAuth App 后的 Client ID（见 6.2） |
| `GITHUB_OAUTH_CLIENT_SECRET` | 同一 OAuth App 的 Client Secret |
| `SESSION_SECRET` | 自行生成随机串，≥32 字符，例如 `openssl rand -base64 48`；用于签发会话与 OAuth state Cookie |
| `OAUTH_REDIRECT_URI` | 可选；若设置必须是 `<WORKER_ORIGIN>/api/auth/callback`，不设置则从请求 origin 自动推导 |

Worker 非密变量已经在 `wrangler.toml`：`GITHUB_REPO=Hisou-Tenshi/cognitive-evolution-engine`、`ALLOWED_GITHUB_LOGIN=Hisou-Tenshi`、`SITE_ORIGINS=https://hisoutenshi.uk,https://hisou-tenshi.github.io`。部署需要 Cloudflare 账号登录（`wrangler login`）或 `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID`；后两者仅用于部署，不是 Worker 运行密钥。

### 6.2 OAuth App

GitHub → Settings → Developer settings → OAuth Apps → New OAuth App：

- Application name：`Horizons feedback`
- Homepage URL：`https://hisoutenshi.uk/horizons/`
- Authorization callback URL：`https://<你的 Worker 域名>/api/auth/callback`（例如默认 `https://cee-horizons-feedback.<account-subdomain>.workers.dev/api/auth/callback`；若自定义域名如 `https://cee-api.hisoutenshi.uk` 则用该域名）。GitHub OAuth App 每个应用只填一个回调；本地开发另建一个 `http://localhost:8787/api/auth/callback` 的 App。

### 6.3 部署步骤

本机原 Node 为 v22.14.0，而固定版本 `wrangler@4.177.0` 要求 Node ≥22.19；请先切到 Node 22.19+，并确保 npm registry 可用。

```bash
cd cloudflare
npx wrangler login                # 或 export CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID
printf '%s' "$GITHUB_DISPATCH_TOKEN"   | npx wrangler secret put GITHUB_DISPATCH_TOKEN
printf '%s' "$GITHUB_OAUTH_CLIENT_ID"  | npx wrangler secret put GITHUB_OAUTH_CLIENT_ID
printf '%s' "$GITHUB_OAUTH_CLIENT_SECRET" | npx wrangler secret put GITHUB_OAUTH_CLIENT_SECRET
openssl rand -base64 48 | npx wrangler secret put SESSION_SECRET
npm install
npm run dry-run                   # wrangler deploy --dry-run --outdir dist
npm run deploy                    # 发布 Worker + Cron Trigger
```

部署后：

1. 访问 `GET https://<WORKER_ORIGIN>/healthz` 应返回 `{"ok":true,...}`。
2. Cloudflare Dashboard → Workers & Pages → `cee-horizons-feedback` → Triggers 应显示 Cron `0 20 * * *`（UTC；即每天北京时间 04:00 触发，次日时钟日期）。
3. 可选：验证 `POST /api/dispatch` 触发一次 dry run；或看 Actions 是否收到下一个 cron 的 `daily-run`。

### 6.4 绑定站点反馈面板

Worker 可用后，在公开代码仓设置 **Actions Variable**（不是 Secret）：

```bash
gh variable set FEEDBACK_API_BASE -R Hisou-Tenshi/cognitive-evolution-engine --body "https://<WORKER_ORIGIN>"
```

然后将面板绑定进已发布的静态页（不能只改 Actions Variable；静态页面的 `api_base` 是构建时写入 HTML 的）：

```bash
# 在一个新的隔离目录操作 Pages，避免影响你的本地主页工作区
git clone --depth 1 --filter=blob:none --no-checkout https://github.com/Hisou-Tenshi/Hisou-Tenshi.github.io /tmp/horizons-pages
git -C /tmp/horizons-pages sparse-checkout init --cone
git -C /tmp/horizons-pages sparse-checkout set horizons
git -C /tmp/horizons-pages checkout main

python scripts/prepare_public_root.py \
  --pages-repo /tmp/horizons-pages --output /tmp/horizons-live --seed-data-dir data

CE_FEEDBACK_API_BASE="https://<WORKER_ORIGIN>" cognitive-engine build-site \
  --public-data-dir /tmp/horizons-live/data --output-dir /tmp/horizons-site

python scripts/publish_horizons.py \
  --pages-repo /tmp/horizons-pages --site-dir /tmp/horizons-site \
  --data-dir /tmp/horizons-live/data --run-id bind-feedback --push
```

或者等 Worker 部署并设好 Variable 后，等下一次每日 cron 的正式发布重新渲染站点即可自动带上反馈入口。绑定后用 `Hisou-Tenshi` 账号在关于页登录并提交一条测试反馈，确认私有状态仓收到反馈 commit、Pages 未产生反馈写入。

## 7. 手动试运行与已知边界

- GitHub 手动真实 Dry Run：`gh workflow run daily-run.yml -R Hisou-Tenshi/cognitive-evolution-engine -f dry_run=true -f live_llm=true`；已完成云端验收（run `51582827915`），不会发布到 Pages，但会消耗真实接口费用并写私有 Run 状态。
- 本地离线和真实接口 Dry Run 均保留 `--dry-run --live-llm` 用法；真实发布必须显式 `--no-dry-run`。
- Cloudflare 尚未部署，因此当前线上只有已部署的静态空壳；`daily-run` 不会自行定时运行。
- 首次正式发布或每日真实发布会产生外部 API 调用费用；Cloudflare 定时任务在部署 Worker 后按用户要求配置为 `dry_run=false, live_llm=true`，部署前请确认这一点。若暂时不想自动正式发布，可在部署后先不要启用 Cron（或改 Worker 的 scheduled payload 为 `dry_run: true`）。
- 未做：Cloudflare 实际部署、线上 OAuth 登录、真实反馈 dispatch 入库、正式文章发布。Cloudflare 部署前需要用户授权/提供 Cloudflare 账号凭据并创建 GitHub OAuth App；本环境已验证 Node 24 可运行 Wrangler，但 `wrangler whoami` 明确未登录。
