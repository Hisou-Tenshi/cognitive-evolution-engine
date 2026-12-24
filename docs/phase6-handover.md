# Phase 6 交接：Horizons 已上线，等待首次云端定时 tick

> 更新时间：2026-12-24 21:45 CST。与 [Phase 6 交付说明](phase6-delivery.md) 配套；旧版“Cloudflare 待部署 / 凭据待配置”的内容已过时并全部替换。

## 1. 接手时先知道这三件事

1. **系统已经上线**：<https://hisoutenshi.uk/horizons/> 可访问，独立视觉与响应式布局已验收；Pages 仓只在 `horizons/` 子路径发布，个人主页根样式与 `CNAME` 未改。
2. **定时已启用，不需要手动补一次真实运行**：Cloudflare Worker 的 Cron 为 `0 20 * * *` UTC，即北京时间次日 04:00；scheduled payload 为 `dry_run:false, live_llm:true`。交接时（21:45 CST）尚未到首个 20:00 UTC，因此没有观测到首个定时 tick，也没有正式管线发表的文章。线上唯一文章 `20261224-feedback-acceptance-sample` 是人工手写、页面明确注明“非正式”的反馈验收样题。
3. **反馈端到端已经成功一次**：浏览器 → GitHub OAuth（Owner only）→ Worker → GitHub Actions → 私有状态仓判分入库；Pages 从未收到反馈写入。完整的证据与哈希见交付说明。

## 2. 资产与入口

| 资产 | 位置 |
| --- | --- |
| 公开代码仓 | <https://github.com/Hisou-Tenshi/cognitive-evolution-engine> |
| 私有状态仓 | `Hisou-Tenshi/cognitive-evolution-engine-state` |
| Pages 发布仓 | `Hisou-Tenshi/Hisou-Tenshi.github.io`，只维护 `horizons/` |
| 线上站点 | <https://hisoutenshi.uk/horizons/> |
| Worker 源站 | `https://cee-horizons-feedback.shiki-no-omusubi.workers.dev`；`/healthz` 可用 |
| OAuth 回调 | `https://cee-horizons-feedback.shiki-no-omusubi.workers.dev/api/auth/callback` |
| 每日流水线 | `.github/workflows/daily-run.yml` |
| 反馈入库 | `.github/workflows/feedback.yml` |
| 根 Pages 缓存清理 | Pages 仓 `.github/workflows/purge-cloudflare-cache.yml` |
| 云端配置 | `cloudflare/wrangler.toml`、`cloudflare/src/index.js`、`cloudflare/README.md` |

本地源仓库工作区是 `/Users/page/Documents/GitHub/cognitive-evolution-engine`。不要直接在 Pages 仓根改主页；源码仓的 `scripts/prepare_public_root.py`、`publish_horizons.py` 与 `sync_private_state.py` 负责隔离检出与原子发布。密钥只在被忽略的 `.env` / CI Secrets / Cloudflare Secrets 中。

## 3. 运行链路

### 每日 04:00（北京时间）

```text
Cloudflare Cron UTC 20:00
  → Worker scheduled → repository_dispatch daily-run {dry_run:false, live_llm:true}
  → daily-run.yml：代码 + 隔离 Pages checkout + 隔离私有状态 checkout
  → prepare_public_root.py → cognitive-engine run
  → 成功且非 Dry Run：publish_horizons.py 原子替换 Pages/horizons/ 并推送
  → always：sync_private_state.py 把运行记录提交回私有仓
```

- 手动 `workflow_dispatch` 默认 `dry_run=true, live_llm=true`。它仍会花模型和检索额度，只是不写 Pages。需要用户明确授权后再跑。
- `repository_dispatch` 的 `daily-run` 缺省按 Dry Run；只有明确的 `dry_run=false` 才发布。当前 Cron 已经是发布模式。
- `daily-run.yml` 没有 GitHub `schedule` 触发器。只有 Cloudflare 定时，避免双跑。
- 某次失败不会自动发文章；运行状态会落在私有仓，便于定位后重试。

### 文章页反馈

```text
文章页 community.js
  → Worker /api/auth/login → GitHub OAuth（仅公开 profile）→ /api/auth/callback
  → HttpOnly/Secure/SameSite=None 的 HMAC 会话 Cookie
  → POST /api/feedback，带 owner 会话与 allowlisted Origin
  → Worker 202 queued:true + repository_dispatch feedback-submitted
  → feedback.yml（校验 Owner）→ feedback submit → 判分/更新私有画像 → 推送私有仓
```

- 浏览器不接触 GitHub access token；GitHub token 只在 Worker 内读取公开 profile 后丢弃。Cookie 里只有签名后的 `login / avatar_url / iat / exp`。
- 前端与本地导出仍可用；服务没有响应时，本地导出的 FeedbackSubmission 仍可保存。
- 已修 `community.js`：Worker 的 `202 {ok:true, queued:true}` 只显示“已安全入队”，不再误报已完成。

## 4. 密钥：现状与后续动作

**现在没有必须新建的 GitHub Actions Secret。** 完整名称与用途见 [交付说明第 5 节](phase6-delivery.md#5-密钥与当前需要用户做的事)。简述：

- 代码仓 Actions 的 12 项已配置：模型/Embedding/Tavily 共 10 项，加 `PAGES_REPO_TOKEN`、`PRIVATE_STATE_REPO_TOKEN`。后两项已在 2026-12-24 更新为两个仅对各自仓库有 Contents 读写权限的 fine-grained PAT，不再复用全权限经典令牌。
- 代码仓 Variable `FEEDBACK_API_BASE` = Worker 源站。
- 根 Pages 仓已有 `CLOUDFLARE_API_TOKEN`、`CLOUDFLARE_ZONE_ID`，缓存清理 workflow 验证成功（`purged 19/19`）。
- Worker Secrets：`GITHUB_DISPATCH_TOKEN`、`GITHUB_OAUTH_CLIENT_ID`、`GITHUB_OAUTH_CLIENT_SECRET`、`SESSION_SECRET`。
- Worker 非密变量：`GITHUB_REPO`、`ALLOWED_GITHUB_LOGIN`、`SITE_ORIGINS`；`OAUTH_REDIRECT_URI` 可不设，当前由请求 origin 推导。
- **建议撤销** `.env` 中的 7 天全权限 `FULL_TOKEN_TEMP`（部署链路现在不再需要它），随后从本地 `.env` 删除。只轮换凭据时，用 Cloudflare Worker Secrets 或 GitHub repo Settings 更新对应项，切勿写入仓库。

## 5. 本次验证到什么程度

- 离线：Python **148 passed**、ruff 通过；Cloudflare **64/64** Node 测试通过，真实 workerd 本地路由验证通过，Worker 已实际部署。
- 托管真实 Dry Run：run `51582827915` 成功（20 次调用、276,503 Token、17m50s，完成全部阶段，`publish` 按 Dry Run 跳过，不写 Pages）。随后 run `51590846386` 在 `publish` 因数学正文 `}}` 被误判模板占位符失败。
- 发布门禁修复：模板占位令牌检测跳过公式区域，保留 `PLACEHOLDER` / `TODO:` / `[待补充]` 等检查。新增回归测试与失败产物验证；**未再付费整跑**。该修复必须进入 `main` 后 Actions 才能使用，随本次文档一并提交。
- 线上：Horizons 独立重设计、桌面与移动视口截图验收、资源指纹加载、OAuth 实际登录、owner 限制、真实反馈提交 → run `51594467556` success → 私有提交 `c6191dc4`。Pages 无反馈写入。
- 未验证：首个真实 Cron tick 与实际正式发布；不把此项标为已完成。

## 6. 后续检查清单

- [ ] 下一次北京时间 04:00 后，在公开仓 Actions 检查 `daily-run` 最新运行，确认上游为 `cloudflare-cron`、`dry_run=false`，并查看是否真实发布成功。
- [ ] 核对私有状态仓新增本次 run 的最终状态、修订与预算；若失败，先看 `error_summary`，不盲目重跑付费流程。
- [ ] 若发布成功，访问 <https://hisoutenshi.uk/horizons/> 检查新文章、样式、公式、内链与移动端；正式管线成功后才能把 Phase 7 标为完成。
- [ ] 每 7 天左右复核 OAuth App / PAT 到期与最小权限，撤销不再使用的凭据。
- [ ] 若要手动触发，只由 owner 明确授权后执行；此前不要因“测试”产生正式发布或付费调用。

## 7. 已知边界

- 模型/检索/GitHub/Cloudflare 的可用性不能保证每次成功；失败状态落盘在私有仓。
- 示例文章是人工验收数据，不是 generator 成品；它只证明反馈 UI、OAuth、dispatch、判分与入库闭环。
- 本次交接不含任何真实密钥值；在日志、截图或文档中补密钥时先脱敏。
