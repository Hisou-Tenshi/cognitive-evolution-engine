# Phase 6 交付说明：远端仓库、自动化与 Horizons 发布

> 更新：2026-12-24 23:12 CST。Phase 6 已落地：公开/私有仓库、Pages/Horizons、Actions、Cloudflare Worker、定时配置、GitHub OAuth 与反馈入库均有实际验收证据。**尚未由正式管线发布文章**；线上唯一文章是明确标注「非正式、仅验收」的手写样题。云端定时已按用户要求配置为正式发布载荷，下一次 UTC 20:00 触发尚未观测。

## 1. 当前状态

| 项目 | 状态 | 证据 / 位置 |
| --- | --- | --- |
| 公开代码仓 | 已创建并推送 | <https://github.com/Hisou-Tenshi/cognitive-evolution-engine> |
| 私有状态仓 | 已创建并推送 | `Hisou-Tenshi/cognitive-evolution-engine-state`（private） |
| Pages / Horizons | 已发布并验证 | <https://hisoutenshi.uk/horizons/>；Pages 仓 `horizons/` 子目录；根主页与 `CNAME` 未改 |
| Horizons 视觉 | 已从零重写并部署 | 「地平线观测档案」设计；模板、样式、脚本独立，不沿用主页或旧临时样式 |
| Actions：daily-run | 已启用；托管真实 Dry Run 一次成功 | `.github/workflows/daily-run.yml`，run `51582827915` |
| Actions：feedback | 已启用；真实反馈已入库并提交到私有仓 | `.github/workflows/feedback.yml`，run `51594467556`；私有提交 `c6191dc4` |
| Cloudflare Worker | 已部署且健康检查通过 | <https://cee-horizons-feedback.shiki-no-omusubi.workers.dev/healthz> |
| Cloudflare Cron | 已随部署生效，配置 `0 20 * * *`（UTC） | 即北京时间次日 04:00；实际触发尚待观察 |
| 线上 OAuth | 实际登录成功，owner 限制生效 | 浏览器 OAuth 后 `/api/me` 返回 `authenticated:true, login:Hisou-Tenshi`；匿名受保护接口返回 401 |
| 线上反馈 | 端到端成功 | Worker 返回 202 + `queued:true` → Actions 判分入库 → 私有仓 feedback 记录；Pages 无反馈写入 |
| 公开数据绑定 | 已绑定 Worker | Actions Variable `FEEDBACK_API_BASE=https://cee-horizons-feedback.shiki-no-omusubi.workers.dev` |
| 凭据 | Actions / 根 Pages / Worker 所需值均已配置 | 见第 5 节；临时 `FULL_TOKEN_TEMP` 已不再被部署链路需要，建议撤销 |
| 正式管线文章发布 | 未执行 | 当前仍是 Dry Run 验收 + 手写样题；Cron 首次触发前无正式发布记录 |

## 2. 自动化链路

### 2.1 每日流水线

```text
Cloudflare Cron（UTC 20:00 = 北京时间次日 04:00）
  → Worker scheduled handler → GitHub repository_dispatch: daily-run
    {source:"cloudflare-cron", dry_run:false, live_llm:true, scheduled_for}
  → Actions daily-run.yml
    checkout 代码 → 隔离 checkout Pages 与私有状态 → prepare_public_root.py
    → cognitive-engine run（隔离 public root）
    → 非 Dry Run 时 publish_horizons.py 原子换入 Pages/horizons/ 并推送
    → always：sync_private_state.py 提交并推送私有运行状态
```

- 手动 `workflow_dispatch` 默认 `dry_run=true, live_llm=true`；仍消耗真实模型与检索额度，但不写 Pages。
- `repository_dispatch: daily-run` 载荷缺省按 Dry Run；只有明确 `dry_run=false` 才发布。
- `daily-run.yml` 无 `schedule` 触发器；定时由 Cloudflare Worker 唯一承担。
- 发布脚本只操作 Pages 仓 `horizons/`，不动根主页、`CNAME` 或其它目录；源码仓 `data/` 不接收运行结果。

### 2.2 OAuth 与反馈

```text
Horizons 文章页社区面板（community.js）
  → Worker /api/auth/login → GitHub OAuth（仅 Public profile 读取）→ /api/auth/callback
  → HttpOnly/Secure/SameSite=None 的 HMAC-SHA256 会话 Cookie（不把 GitHub token 交给浏览器）
  → 浏览器带 owner 会话 POST /api/feedback
  → Worker 校验会话、来源 Origin、FeedbackSubmission → repository_dispatch: feedback-submitted
  → feedback.yml 校验事件与 github.actor → feedback submit --source web_export
  → 判分、更新私有理解画像、提交并推送私有状态仓；不改 Pages
```

- Worker 只允许 `ALLOWED_GITHUB_LOGIN=Hisou-Tenshi`；`SITE_ORIGINS=https://hisoutenshi.uk,https://hisou-tenshi.github.io`。
- 未启用 Worker 绑定时，本地导出/复制反馈仍可用。
- 前端处理 Worker 的 `202 {ok:true, queued:true}`，文案明确为「已安全入队」，不会把排队误报为已完成。

## 3. Horizons 页面设计

- 全部模板、`static/css/style.css`、`static/js/site.js` 从零实现，不复用主页或旧临时样式。
- 设计语言「地平线观测档案」：暖纸 / 墨色 / 朱砂强调、零圆角、细线分栏、衬线大标题、等宽档案索引、观测图版；自动深色模式为墨底纸字与珊瑚强调。
- 页面覆盖首页、文章详情（目录/阅读进度/自测/四态把握度/导出/参考资料/相关推荐）、文章档案与筛选、学科地图、知识索引、关于、404，以及文章页社区反馈面板。
- 保留 Phase 5 功能与离线 KaTeX；1440px 桌面与 390px 移动视口截图验收无横向溢出。反馈提交前后已用真实线上页面截图确认状态变化。
- 静态资源改用内容指纹 `?v=<sha256 前 8 位>`，Cloudflare 缓存不会持久钉住旧 CSS/JS；根 Pages 仓的 `stamp-assets.mjs` 已跳过 `horizons/`，避免误改 vendored KaTeX 触发 purge 失败。根仓 `purge-cloudflare-cache` 成功后日志为 `purged 19/19`。

## 4. 验证记录

### 4.1 离线回归

- Python 全量：`.venv/bin/pytest -q` → **148 passed**（2026-12-24，Mock；不调用付费接口；新增占位门禁与资源指纹/queued 回归）。
- `ruff check` 对新改相关文件通过。
- Worker：`cd cloudflare && node --test` → **64/64 passed**；workerd 本地实际启动覆盖 `/healthz`、OAuth Redirect、伪造 state 拒绝、匿名 401、CORS 预检与 scheduled 路由。入口仅导出可调用 handler（常量已移至 `src/constants.js`），修复 workerd `Incorrect type for map entry 'MAX_DISPATCH_BYTES'` 阻断。
- Worker 已实际部署成功：Cloudflare 激活 100% traffic 的部署；输出显示 `Deployed cee-horizons-feedback triggers` 与 `schedule: 0 20 * * *`。线上 `/healthz` 返回 `{"ok":true,"service":"cee-horizons-feedback",...}`。

### 4.2 托管真实 Dry Run

- **成功基线**：[run `51582827915`](https://github.com/Hisou-Tenshi/cognitive-evolution-engine/actions/runs/51582827915)，commit `00a23fb`，`workflow_dispatch`，`dry_run=true, live_llm=true`，17m50s。私有 run `20261224T121539Z-1d337c`：`status=completed, current_stage=publish, revision_count=2, error_summary=null`；20 次 LLM 调用、276,503 Token（上限 30 / 400,000）；选中文 `20261224-interstellar-ice-quantum-tunneling`；`publish` 按 Dry Run 跳过；公开仓与 Pages 均未写，私有状态已推送。
- 该轮修复了真实模型四类问题：ZPD 候选级容错、Provider 修复调用预算保留真实 Schema 信息、给 reviewer 留修复余量、`ResearchDossier` 的 `text→statement` 与超额列表尾部规范化；研究与审核硬校验未放宽。
- **后续真实 Dry Run 暴露的发布门禁 bug**：[run `51590846386`](https://github.com/Hisou-Tenshi/cognitive-evolution-engine/actions/runs/51590846386)（commit `2bc05f8`）在 `publish` 失败：`template placeholder marker found: '}}'`。失败文章为 `20261224-spiked-covariance-detectability-threshold`，其正文包含合法的 LaTeX 嵌套花括号（例如 `\lambda_{\text{out}} = ... \left(1+\frac{\gamma}{\theta}\right)`）。旧门禁把任意 `}}` 视作模板占位符，误杀正常数学。
- **修复**：`publishing/publication.py` 保留 `PLACEHOLDER`、`TODO:`、`[待补充]`、`LOREM IPSUM` 检查，并将模板检测限定为普通文本中形如 `{{title}}` / `{{ article_summary }}` / 简单过滤器的未解析模板令牌；数学区（`$…$`、`$$…$$`、`\(...\)`、`\[...\]`）内的合法 LaTeX 分组不误判。新增 `tests/test_publication_placeholders.py`（覆盖 `\underbrace`、`\frac{{a}}{{b}}`、花括号集合与真实模板占位符），并对失败产物原文验证 `find_placeholder_marker(body) is None`。**该修复没有重新调用付费接口重跑整条管线**；这是对已知 bug 的确定性回归验证，不是新一轮成功 Dry Run。

### 4.3 线上反馈验收

- 真实 GitHub OAuth 登录后，`GET /api/auth` 链路的 `/api/me` 返回 `authenticated:true, login:Hisou-Tenshi`；匿名调用 `/api/feedback` 返回 401。
- 线上手写样题页面（URL `/horizons/articles/20261224-feedback-acceptance-sample/`）绑定 Worker。用真实线上页面（独立 headless Chrome profile）完成四题自测与把握度选择并点击提交，Worker 返回 202 `queued:true`，UI 展示「已安全入队」；Actions run [`51594467556`](https://github.com/Hisou-Tenshi/cognitive-evolution-engine/actions/runs/51594467556) success，私有仓提交 `c6191dc4`（`chore(feedback): ingest fb_26658def4f6816c1`）新增 `runtime/feedback/records/fb_26658def4f6816c1.json` 并更新 `feedback/domain_profiles.json`。答案为真实判分：正确/错误/不确定分别入库，其中一道看不懂标记保留为 skipped 信号不改能力值。Pages 未收到反馈写入。
- 样例是人工手写、非正式管线产物，明示只用于系统反馈/入库验收。

### 4.4 安全与隐私

- 私有状态、作答、画像、运行产物只在私有仓或隔离 runner 临时目录；公开仓无真实反馈/状态数据。
- Worker 只读取 GitHub public profile；OAuth access token 不写浏览器、不落盘；会话 Cookie `HttpOnly; Secure; SameSite=None` 且 HMAC 签名；state 防 CSRF。
- OAuth 回调地址为 `<WORKER_ORIGIN>/api/auth/callback`，已在 GitHub OAuth App 设置并实际走通。
- 所有真实密钥仅在本地被忽略的 `.env`、GitHub Actions Secrets 或 Cloudflare 加密 Secrets；仓库与文档不包含真实值。

## 5. 密钥与当前需要用户做的事

### 5.1 结论：当前没有必须新建的 GitHub Actions Secret

公开代码仓 Actions 的 12 项 Secrets 已配置，其中两项仓库操作令牌已用用户在 `.env` 中新建的 `github_pat_...` fine-grained PAT 更新（updatedAt 为 `2026-12-24T12:54:49Z` / `12:54:51Z`），不再临时复用全权限令牌：

| 名称 | 用途 | 权限建议 |
| --- | --- | --- |
| `PAGES_REPO_TOKEN` | Actions checkout / 推送 Pages 仓 | 仅 `Hisou-Tenshi/Hisou-Tenshi.github.io`，Contents: Read and write |
| `PRIVATE_STATE_REPO_TOKEN` | checkout / 推送私有状态仓 | 仅 `Hisou-Tenshi/cognitive-evolution-engine-state`，Contents: Read and write |
| 其余 10 项 | 模型、Embedding、Tavily 检索 | 已配置（`LLM_PROVIDER/BASE_URL/MODEL/API_KEY`、`EMBEDDING_BASE_URL/MODEL/DIM/SEND_DIMENSIONS/API_KEY`、`TAVILY_API_KEY`） |

Actions Variable `FEEDBACK_API_BASE` 已设为上面的 Worker 源站（非 Secret）。

### 5.2 根 Pages 仓

`Hisou-Tenshi/Hisou-Tenshi.github.io` 的 Actions Secrets `CLOUDFLARE_API_TOKEN`、`CLOUDFLARE_ZONE_ID` 已存在并用于缓存清理；修复后 workflow run `51595337945` success，日志 `purged 19/19`。

### 5.3 Worker / OAuth 已配置项

Cloudflare Worker（`cee-horizons-feedback`）已设置加密 Secrets：

- `GITHUB_DISPATCH_TOKEN`：用户 `.env` 中新建的 `github_pat_...`；仅用于向 `Hisou-Tenshi/cognitive-evolution-engine` dispatch `daily-run` / `feedback-submitted`。
- `GITHUB_OAUTH_CLIENT_ID`、`GITHUB_OAUTH_CLIENT_SECRET`：GitHub OAuth App 凭据；App 的 Authorization callback URL 为 `https://cee-horizons-feedback.shiki-no-omusubi.workers.dev/api/auth/callback`。
- `SESSION_SECRET`：本机随机生成并只写入 `.env` 与 Cloudflare Secrets（HMAC 签发会话/state，≥32 字符）。
- `OAUTH_REDIRECT_URI` 未设，Worker 由请求 origin 自动推导（与已配置回调一致）。
- 非密变量：`GITHUB_REPO=Hisou-Tenshi/cognitive-evolution-engine`、`ALLOWED_GITHUB_LOGIN=Hisou-Tenshi`、`SITE_ORIGINS=https://hisoutenshi.uk,https://hisou-tenshi.github.io`。

### 5.4 建议清理（不是新建）

- 部署链路已不再依赖 `FULL_TOKEN_TEMP`；建议在 GitHub 撤销该 7 天全权限 classic token，并从本地 `.env` 删除。保留它只会扩大权限面。
- 轮换凭据时：Actions token 在仓库 Settings → Secrets 更新；Worker secret 用部署工具的 secret 更新或 Cloudflare Dashboard；不要提交 `.env`。

## 6. Cloudflare 配置与后续操作

- Worker 源站：`https://cee-horizons-feedback.shiki-no-omusubi.workers.dev`。
- Cron Trigger：`0 20 * * *` UTC，即北京时间每日 04:00。
- 当前 scheduled 载荷按用户要求为 `dry_run=false, live_llm=true`：下一次触发会真实调用模型/检索并尝试正式发布到 Pages `horizons/`。这是已启用状态，不是待授权状态。
- 截止本文更新（约 21:40 CST）尚未到首个 UTC 20:00 触发时刻，故「cron 实际触发一次并成功跑完」仍未证实；请在下一次 04:00 后检查 Actions `daily-run` 与私有状态 run。
- 注意：最新发布门禁修复必须在默认分支 `main` 上才会被 Actions 取到；本文档随修复提交一起推送。实际触发结果以 GitHub Actions 为准。
- 手动 Dry Run（需显式授权/确认费用）：`gh workflow run daily-run.yml -R Hisou-Tenshi/cognitive-evolution-engine -f dry_run=true -f live_llm=true`。
- 手动正式发布：`-f dry_run=false`；会产生真实 API 费用并写 Pages。此前没有手动正式发布过；云端 Cron 首次触发将自行开始。

## 7. 边界与剩余风险

- 本交付完成 Phase 6 工程化闭环与反馈端到端验收；**不把正式管线文章存在性/质量标为已验收**。线上样题不是正式文章。
- 单次真实 Dry Run 成功与后续一次门禁失败都已如实记录；最新门禁修复通过离线回归 + 对失败文章的实际数据验证，但没有再次付费整跑。
- 外部模型、检索、GitHub/Cloudflare 的可用性无法保证未来每次 cron 成功；状态在私有仓，失败摘要会同步，可在恢复后重试。
- 相关实现：`cloudflare/src/index.js`、`cloudflare/src/constants.js`、`cloudflare/wrangler.toml`；`scripts/prepare_public_root.py`、`scripts/publish_horizons.py`、`scripts/sync_private_state.py`；`src/cognitive_engine/publishing/publication.py`；`templates/`、`static/`。

---

## 8. 2026-12-24 晚间第二补丁（学科分类 v2、学习上下文、作答体验、品牌）

- **学科分类 v2**：14 个一级门类（13 正式 + 1 个开放缓冲区 `buffer_emerging`）、13 个正式门类共 112 个固定二级基础标签；缓冲区不设固定标签，只接收待审新 snake_case ID。一级门类等权 1/14。线上旧验收样题和私有画像/记录已迁移到新 ID，文章学科覆盖权重 0.7/0.3 与画像数值保持不变；历史旧 ID 的测试 fixture 已切换。详见 `config/disciplines.yaml`、`docs/architecture.md` §21–24、`docs/data-schemas-draft.md` §4.1–4.2。
- **学习上下文与自评**：私有仓人工整理的 `profile/learner_profile.json` 保留作 provenance；`scripts/derive_learner_context.py` 通过白名单派生出规范化 `profile/learner_context.json`（学习偏好短指令、相关先修假设/兴趣锚点、两轴难度 EWMA），新 Schema `schemas/learner_context.schema.json`。反馈新增可选 `difficulty_ratings{knowledge_difficulty,language_difficulty}`（均 1..5，出现时两轴齐全），旧记录兼容；整体 step 0.35、按覆盖权重分账的各学科 step 0.35×clamp(weight,0.25,1.0)，只调教学难度、不动掌握度 μ/Beta。
- **作答与本地判卷**：每篇文章开头 10 个 rating radio（两轴 1..5）；选项在每次页面加载时由浏览器 Fisher-Yates 随机排序，题干字母与解析顺序同步；默认混合题种概率且题数 ≥4 时每篇至少各有一单选/多选。正确答案、逐项解析与整题解析初始 `hidden`，只在点击“查看结果与解析（仅本页）”后由纯前端本地判卷并揭示所有题；未作答/完全不会不计分、修改答案自动隐藏、无需登录/不调用接口/不写仓库。CLI 与社区登录提交仍是明确分开的流程。
- **发布前回归修复**：手工重建线上站时发现 `prepare_public_root.py` 的 seed 回填会覆盖同名 live registry（空 `knowledge/concepts.json` 会触发公开数据门禁）；已改为 `_copy_missing_files`，只补缺失文件、绝不覆盖线上数据，并在 `test_phase6_delivery.py` 添加同名冲突回归断言。重建后 1 篇文章、21 页、无断链，旧注册表条目完整保留。
- **品牌**：保留从零设计的纸墨/朱砂观测台年鉴视觉，不复制主页或旧临时 CSS；页眉合并主站鸟居/「全人類の緋想天」与 Horizons 标识（竖线分隔）、页脚有主站格言/署名延续、单色太阳图版 favicon，首页图版 01 全站复用同一内联图版。随站 `LXGW WenKai` 子集字体保留 SIL OFL 许可证 `static/fonts/wenkai-OFL.txt`。
- **最终离线验证（2026-12-24 23:10 CST）**：`pytest -q` **157 passed**；`ruff check .` 全绿；Cloudflare Worker `node --test` **64/64 pass**；`git diff --check` 无空白错误；导出 JSON Schema **32 个**。真实浏览器（隔离 headless Chrome + 本地静态服）实测：6 题中 6 个解析初始全部 `display:none`；12 次刷新观察到 q1 9 种/q2 11 种不同选项序列；填入 1 对 1 漏选后本地判卷显示答对 1/2、揭示全部 6 题解析；修改把握度后全部自动隐藏并需重查；两刻度 10 个 radio，填满两轴才导出 `difficulty_ratings`，只填一项不导出；无 JS 异常，390px 移动端 `scrollWidth===innerWidth`。**
