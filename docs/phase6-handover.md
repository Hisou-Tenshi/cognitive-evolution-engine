# Phase 6 完成移交记录（2026-12-24）

> 状态：代码、仓库、Actions、Horizons 视觉与托管真实 Dry Run 已完成。原文中“Phase 6 尚未开始”、`/cee/` 方案比较与 Actions 草案已被实现取代；最终交付事实以本文与 [`phase6-delivery.md`](phase6-delivery.md) 为准。**Cloudflare Worker 尚未部署，线上 OAuth/反馈尚未端到端验证，正式发布尚未执行。**

## 1. 已完成并验证

| 项目 | 结果 |
| --- | --- |
| 公开代码仓 | <https://github.com/Hisou-Tenshi/cognitive-evolution-engine>（public，`main`） |
| 私有状态仓 | `Hisou-Tenshi/cognitive-evolution-engine-state`（private，`main`） |
| 线上站点 | <https://hisoutenshi.uk/horizons/>（Pages 仓 `horizons/` 子路径，根主页与 `CNAME` 未改） |
| Phase 6 代码 HEAD | `00a23fb`（最后一次修复已推送；文档收尾提交见远端日志） |
| 托管真实 Dry Run | [run `51582827915`](https://github.com/Hisou-Tenshi/cognitive-evolution-engine/actions/runs/51582827915)，`success`，17m50s |
| 离线回归 | `135 passed`（`pytest -q`，Mock，不调用付费接口）；`ruff check` 通过；Worker 64 项 Node 测试通过 |
| Worker 本地运行时验收 | 本地 workerd 实际启动通过 `/healthz`、OAuth 登录跳转、伪造 state 拒绝、匿名反馈 401、CORS 预检、scheduled 路由；Wrangler 部署 dry-run 打包成功。已修入口导出常量导致 workerd 无法启动的问题（常量移至 `cloudflare/src/constants.js` 并加回归测试） |
| GitHub Actions | `daily-run.yml` 与 `feedback.yml` 已启用；无 `schedule`，定时由 Cloudflare Worker 承担 |
| Cloudflare Worker | 代码在 `cloudflare/`，**未部署**；当前环境 `wrangler whoami` 未登录，需用户 Cloudflare 凭据与 GitHub OAuth App |

Horizons 为独立“地平线观测档案”设计语言（暖纸/墨/朱砂/等宽索引/衬线标题，自动深色模式）；从零重写模板、`static/css/style.css`、`static/js/site.js` 与反馈面板 `static/js/community.js`，不复用主页或旧临时样式。首次部署后 Cloudflare 曾缓存过一条 CSS 404，缓存过期即恢复；当前首页、关于页与静态资源可取到 200。

## 2. 托管 Dry Run 验收事实

- 运行：run `51582827915`，commit `00a23fb`，`workflow_dispatch`，`dry_run=true`、`live_llm=true`。
- 私有状态：run `20261224T121539Z-1d337c`，state commit `6dd72c6`；`status=completed`、`current_stage=publish`、`revision_count=2`、`replan_count=0`、`error_summary=null`。
- 费用/预算：20 次 LLM 调用、276,503 Token（硬顶 30 / 400,000）；调用分布：`explorer_hints 1`、`explorer_candidates 1`、`value_assess 2`、`dedup_judge 2`、`zpd 3`、`learning_plan 1`、`research_plan 1`、`research_synthesize 1`、`writer 3`、`reviewer 3`、`knowledge_updater 2`。
- 结果：选中文 `20261224-interstellar-ice-quantum-tunneling`；`publish` 按 Dry Run 标为 `skipped`。公开代码仓与 Pages checkout 都记录 `committed=false, pushed=false`；Pages 仓 HEAD 未变；私有运行状态已提交推送。
- 可恢复的验收轨迹（生产 bug 已补测试并推送）：
  1. ZPD 输出带文章级额外键时，候选级容错，不再让可选教学增强拖垮全篇。
  2. Provider 内部格式修复被阶段预算拦截时丢失真实 Schema 原因；外层契约失败被预算拦截时也会丢原因；现在报错保留安全摘要。
  3. `reviewer` 上限 3→4：两次合法修订后若不留下第 4 次格式/契约修复，会丢弃已完成的文章质量改进。
  4. `ResearchDossier` 真实模型把 `SourcedPoint.statement` 写成 `text`，且列表偶尔多出一两项。现在接受 `text` 同义键、只裁剪超额列表尾部；必填、长度、类型、来源白名单和 post-validator 全部保留。`research_synthesize` 上限 3→4、`explorer_hints` 3→2，阶段上限之和仍为 30。

不要把这些兼容改动解读成放松审核或让模型替代确定性代码：研究证据的核验、预算、发布门禁、OAuth owner 限制、私有/公开隔离均未变。

## 3. 仍需用户完成的部署事项

### 3.1 替换 Actions 中临时复用的两个 Secret

`PAGES_REPO_TOKEN` 与 `PRIVATE_STATE_REPO_TOKEN` 目前等于 7 天全权限 `FULL_TOKEN_TEMP`。请分别新建最小权限 fine-grained PAT 并替换：

| PAT | 仅授权仓库 | 权限 |
| --- | --- | --- |
| `PAGES_REPO_TOKEN` | `Hisou-Tenshi/Hisou-Tenshi.github.io` | Contents: Read and write |
| `PRIVATE_STATE_REPO_TOKEN` | `Hisou-Tenshi/cognitive-evolution-engine-state` | Contents: Read and write |

替换后撤销 `FULL_TOKEN_TEMP`；其余模型/检索 Actions Secrets 已配置，不需要重建。

### 3.2 部署 Cloudflare Worker（当前唯一硬阻塞）

本机系统 Node v22.14 不满足 Wrangler 4.177 的 ≥22.19 要求；本次验证使用 bundled Node 24 可运行 Wrangler。仍缺 Cloudflare 登录/API 权限。请选择其一：`cd cloudflare && npx wrangler login` 交互授权，或在本地 `.env`（不要提交）配置 `CLOUDFLARE_API_TOKEN` + `CLOUDFLARE_ACCOUNT_ID` 供部署使用。部署需要以下 Worker secrets：

- `GITHUB_DISPATCH_TOKEN`：新建 fine-grained PAT，仅 `Hisou-Tenshi/cognitive-evolution-engine`，Contents: Read and write；不要复用全权限令牌。
- `GITHUB_OAUTH_CLIENT_ID` 与 `GITHUB_OAUTH_CLIENT_SECRET`：新建 GitHub OAuth App 的凭据；App 回调 URL 必须为 `<WORKER_ORIGIN>/api/auth/callback`。
- `SESSION_SECRET`：随机生成 ≥32 字符，用于 HttpOnly 会话与 OAuth state。
- `OAUTH_REDIRECT_URI` 可选（必须与回调一致）。

Worker 非密变量 `GITHUB_REPO / ALLOWED_GITHUB_LOGIN / SITE_ORIGINS` 已在 `wrangler.toml`。Cron `0 20 * * *` UTC 即次日北京时间 04:00；默认 scheduled 载荷是真实发布（`dry_run=false, live_llm=true`），若还没想启用每日自动正式发布，部署后请先在 Cloudflare 暂停 Cron 或改其载荷。

### 3.3 绑定反馈入口并验证

部署后取 `<WORKER_ORIGIN>`：确认 `/healthz`、Cron Trigger；创建 OAuth App 并设置 Worker secrets；然后设置 Actions Variable `FEEDBACK_API_BASE` 并重新构建站点（`api_base` 是构建时写入 HTML，必须重发布；步骤见 delivery §6.4）。用 `Hisou-Tenshi` 登录，在关于页提交测试反馈，确认私有状态仓新增反馈而 Pages 未被反馈写入。Worker 未配置前页面保留本地反馈导出，不显示社区面板。

## 4. 边界与下一步

- 本次授权允许“完整 Dry Run”，没有执行正式文章发布；`daily-run` 无 schedule，Worker 未部署，不会自行上线或定时运行。
- 正式发布/真正启用 Cron 会产生外部 API 调用费用，并写入 Pages 的 `horizons/`；应先在确认临时令牌替换、密钥最小权限后，手动跑一次 `workflow_dispatch` 且 `dry_run=false` 验收，再启用 Cron。
- Phase 7（首次完整正式试运行与验收）仍待用户单独授权；Cloudflare 凭据与 OAuth App 也由用户创建。

## 5. 关键文件索引

- 交付总览、密钥清单、Worker 部署与绑定命令：[`phase6-delivery.md`](phase6-delivery.md)
- 架构与预算硬顶：[`architecture.md`](architecture.md) §9/§23
- 流水线/工作流：`.github/workflows/daily-run.yml`、`.github/workflows/feedback.yml`
- 发布与隔离脚本：`scripts/prepare_public_root.py`、`scripts/publish_horizons.py`、`scripts/sync_private_state.py`
- Worker：`cloudflare/src/index.js`、`cloudflare/wrangler.toml`、`cloudflare/README.md`
- 视觉与反馈：`templates/`、`static/css/style.css`、`static/js/site.js`、`static/js/community.js`
