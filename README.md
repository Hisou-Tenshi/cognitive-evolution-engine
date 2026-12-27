# Cognitive Evolution Engine

一个面向个人长期认知拓展的有限循环 Agent 系统：每天探索一个值得理解的新主题，研究可靠资料，围绕**原理、机制与因果关系**撰写解释型中文科普文章，并根据用户的客观题反馈（带把握度声明）调整后续文章的讲解深度，而不是把学习变成打卡或考试。

> **许可证**：AGPL-3.0（见 [LICENSE](LICENSE)） ｜ **Python**：3.13（`>=3.13,<3.14`）

## 学科分类 v2（当前生效，2026-12-26 修订缓冲区与 AI 标签）

原 12 门类/77 小类严重偏向少数标签；现改为 **14 个一级门类**：前 13 个正式门类各配一组粗粒度、可复用的**二级基础标签**（合计 113 个固定标签，含「工程、技术与信息」下新增的 `artificial_intelligence_llm`「人工智能与大语言模型」），第 14 个「缓冲区与新兴」是最后的兜底缓冲区。一级门类与 13 个正式门类的固定二级标签保持受控；缓冲区只有在主题与前 13 个一级门类及全部二级标签都完全不沾边、无法归类时才单独启用（`discipline_ids=["buffer_emerging"]`，不与正式门类混用，也不是交叉学科）。缓冲区**不分配强制配重**（`target_share=0.0`），100% 选题目标配重由前 13 个正式门类均分（各 1/13）。缓冲区不要求创建新标签（`subdiscipline_ids` 可留空），也可选填 1 个待审 `snake_case` 新标签，页面标为待人工审核归类。已有的验收样题与私有反馈画像已按显式映射迁移至 v2 ID（权重与画像分数保持不变），Pages 生成页已重建。

| # | 一级门类（discipline_id） | 固定二级标签数 |
|---|---|---:|
| 01 | 哲学、宗教与思想（`philosophy_religion_thought`） | 7 |
| 02 | 历史、考古与遗产（`history_archaeology_heritage`） | 7 |
| 03 | 语言、文学与传播（`language_literature_communication`） | 9 |
| 04 | 艺术与设计（`arts_design`） | 10 |
| 05 | 社会、人类与文化（`society_culture_anthropology`） | 9 |
| 06 | 教育、心理与行为（`education_psychology_behavior`） | 8 |
| 07 | 经济与管理（`economics_management`） | 9 |
| 08 | 政治、法律、军事与治理（`politics_law_military_governance`） | 8 |
| 09 | 数学与自然科学（`math_natural_sciences`） | 9 |
| 10 | 工程、技术与信息（`engineering_technology_information`） | 10 |
| 11 | 农业、食品与兽医（`agriculture_food_veterinary`） | 8 |
| 12 | 医学与健康（`medicine_health`） | 10 |
| 13 | 体育、休闲与生活服务（`sports_leisure_lifestyle_services`） | 9 |
| 14 | 缓冲区与新兴（`buffer_emerging`，独立兜底，不占配重） | 0（新标签可选） |

完整词表与说明见 `config/disciplines.yaml`；设计与校验规则见架构文档 §7 与 §24。

## 当前开发进度（严格分阶段建设，未实现的功能不会声称已完成）

- [x] **Phase 0 — 环境检查**：已确认 Python 3.13、uv、Git、GitHub CLI 与认证条件。
- [x] **Phase 1 — 架构设计**：已完成并通过审阅（含客观题防蒙反馈与双仓隐私隔离 v1.1 修订，以及 Phase 3 启动时的 v1.2 调整）。详见 [`docs/architecture.md`](docs/architecture.md) 与 [`docs/data-schemas-draft.md`](docs/data-schemas-draft.md)。
- [x] **Phase 2 — 项目骨架与基础设施**：项目打包配置、受控学科分类初稿、配置加载与校验、环境变量集中管理、预算守卫、运行状态机与原子 JSON 存储、有限重试、日志隐私脱敏、子进程安全封装、LLM/Embedding Provider 抽象与 OpenAI 兼容薄客户端、Mock LLM/Embedding、pytest/ruff 测试框架（本地初始 commit `c077062`，未添加 remote、未 push）。
- [x] **Phase 3 — 知识系统与确定性逻辑**（已完成，全部离线 Mock 测试，未调用真实 LLM/Embedding 付费接口）：
  - 受控门类与二级基础标签体系（`config/disciplines.yaml`，Phase 3 初稿为 12 门类/77 小类；当前为 v2 的 14 门类/113 固定标签 + 1 个兜底缓冲区（`target_share=0`））、标签父子归属强校验、关键词规范化与近义合并提议（`selection/taxonomy.py`, `selection/keywords.py`）。
  - 多标签 `discipline_weights` 分数分摊守恒、长期/近期窗口覆盖统计、综合选题公式 `S(c)` 与模式赤字/欠覆盖/确定性新颖度计算、确定性排名与有界重规划取候选（`selection/coverage.py`, `selection/scoring.py`, `selection/policy.py`；AST 测试强制 `selection/` 禁读画像与反馈）。
  - 知识记录 Schema、概念/理论/关键词注册表、先修 DAG 无环与词条全局唯一校验、先修关系方向转换、`KnowledgeDelta` 原子纯函数 Apply、种子化出题计划与选项确定性乱序、`ArticleStore`/`KnowledgeStore`、`ZPD` 代码包装 `TeachingSpec`（`knowledge/`、`schemas/`）。
  - **FAISS + SQLite 向量索引**（`retrieval/`）：SQLite `embeddings.sqlite` 存 L2 归一化 float32 向量 BLOB 作为持久事实源，FAISS `IndexIDMap2(IndexFlatIP)` 每命名空间一文件做精确余弦 Top-K；支持 `text_hash` 增量缓存、模型/维度指纹防混算、`revision`/文件损坏自动从 SQLite 重建自愈、四命名空间 `RecallPacket` 召回与代码判重映射（幻觉重合 ID 剔除）。已安装依赖 `faiss-cpu>=1.11,<2`。
  - **客观题反馈与防蒙画像更新**（`feedback/`）：单/多选纯代码判分、全量预检与伪造字段拒绝、四态 `confidence_state` 权重矩阵（`guessing` 权重恒 0、`unknown_unreadable` 不动 μ/C 只记晦涩信号、`unknown_unsolvable` 按 `0.5*base` 温和下调、多学科权重分摊与单篇封顶守恒、时间戳无关内容哈希幂等）、私有目录强制隔离与 `0o600` 权限落盘。
  - **出题阶段预生成错题讲解（替代运行时 LLM 讲解）**：讲解素材在出题时一次性写入 `Option.note`、`Option.misconception`、`Question.explanation`；反馈后 `feedback/explain.py` 纯代码组装 `QuestionReviewBundle`（`build_pre_generated_review`），**零运行时 LLM 调用、不消耗额外 Token、不改画像**。原 `Mistake Explainer` Agent 与 `mistake_explainer.md` 已取消。
  - **`.env` 自动加载与按阶段模型路由配置基础**（`core/config.py`）：`load_settings` 自动读取 `.env`（进程环境变量 > `.env` > `settings.yaml`；显式传 `environ` 则完全隔离 `.env` 与宿主环境）；`LLMStageOverride` 支持各阶段独立配置 `provider/base_url/model/temperature/api_key_env`，跨 host 强制要求独立 `api_key_env` 防 Key 误发。当前 `.env` 配置 DeepSeek（临时全覆盖 LLM）与 Qwen（Embedding），各阶段多供应商分工在 Phase 4 落地。
  - 已导出 **22 个** Draft 2020-12 JSON Schema 至 `schemas/`。
- [x] **Phase 4 — Agent 工作流与 Prompt**（已完成，Mock E2E 测试全绿；另经用户授权做了少量真实 API 冒烟验证）：
  - 7 个 Agent（`ExplorerAgent`、`PlannerAgent`、`ZPDAssessorAgent`、`ResearcherAgent`、`WriterAgent`、`ReviewerAgent`、`KnowledgeUpdaterAgent`，位于 `src/cognitive_engine/agents/`）与 7 个对应 Prompt 文件（`config/prompts/`），共享基类 `AgentStage`（统一 Schema 校验、≤1 次契约修正重试、预算守卫绑定，绝不重复记账）。
  - 三级模型路由：11 个细粒度调用键 → 角色回退键（`explorer`/`planner`/`researcher` 等）→ 默认 `llm`；支持 `max_output_tokens` 覆盖与跨 host 强制 `api_key_env`。
  - `ContextAssembler`（`core/context.py`）最小上下文组装与预算截断；选题/评估/判重/研究 Context 零画像硬断言（非 `zpd` Context 出现 `profile_summary` 立即终止）。
  - Researcher 固定 3 步（`plan_research` → 纯代码 `collect_materials` → `synthesize`）：OpenAlex 主检索 + Crossref 兜底（实测 Crossref `/works` 429、OpenAlex 200）、DOI 标题相似度核验、SSRF 防护、来源 ID 白名单过滤、单轮预算（查询 8/抓页 15）与运行级总预算（查询 24/抓页 45）分层。
  - 纯代码硬门禁（`publishing/gates.py`）与 Reviewer 代码强制覆盖（`enforce_review_overrides`）；KnowledgeDelta 代码清洗与内存模拟 Apply。
  - `DailyPipeline`（`core/pipeline.py`）10 阶段有限 DAG：Dry Run 暂存向量索引（临时目录用完即删）、公开 `data/` 与正式画像零写入；Phase 4 阶段 `publish` 显式标 `SKIPPED`（只产私有 staging 产物，HTML 渲染与公开发布在 Phase 5）；支持继承累计预算账本的断点恢复 `resume`。
  - 已导出 **31 个** Draft 2020-12 JSON Schema 至 `schemas/`；全量测试 **109 passed**（总覆盖率 91%，ruff 全绿）。
  - 真实接口实测备注：DeepSeek（`deepseek-v4.1-flash`）`json_schema` 可用，Explorer 3 候选真实冒烟 1 次调用 / 5,371 Token 成功；Qwen Embedding（`qwen3.7-text-embedding`）默认返回 1024 维（Phase 5 收尾已按用户决定切换为显式 **2560** 维并验证）。
- [x] **Phase 5 — 文章渲染与本地静态网站**（已完成；含真实接口 Dry Run 预实测）：
  - Jinja2 模板（`templates/`）：首页、文章列表（年/月分组 + 本地筛选）、文章详情（正文/公式/引用角标/核心概念/分基础与证据两组参考资料/客观检验题区含四态把握度、随机选项与门控解析/反馈 JSON 导出/上一篇下一篇）、学科总览与 14 个门类详情（缓冲区动态列出待审新标签）、知识索引（概念/理论/关键词）、关于页与 404。
  - 本地 vendor **KaTeX 0.19.1**（CSS/JS/auto-render/字体/MIT LICENSE，离线可用）；Markdown + `pymdownx.arithmatex` + `nh3` 白名单消毒；书籍式排版、移动端响应式、`prefers-color-scheme` 深色与 ≥44px 触控热区。
  - 发布层（`publishing/`）：全站内部链接检查、公开树隐私扫描、发布前数据硬门禁、公开 5 目录（`data/articles`、`data/knowledge`、`data/exploration`、`data/embeddings`、`site`）两步 rename 原子提交 + Journal 回滚 + 崩溃恢复；Dry Run 仅渲染私有 `dry_run_preview/site/` 且公开零写入。
  - CLI：`run`（默认离线 Mock Dry Run；`--dry-run --live-llm` 真实接口隔离 Dry Run；`--no-dry-run` 原子发布）、`build-site`、`serve`（`127.0.0.1` 只读）、`feedback submit/list/review`。
  - 初始公开 `data/` 空 JSON 已落盘；全量测试 **124 passed**、总覆盖率 90%、ruff 全绿。
  - **真实接口 Dry Run 预实测成功**（`run --dry-run --live-llm`，DeepSeek + Qwen + 真实检索）：18 次 LLM 调用、242,209 Token、约 23 分钟，产出 5,169 字文章（6 题、12 个核验来源、1 轮修订后审稿 pass）与 109 文件私有预览站点；公开 `data/` 与正式画像零写入。预实测中修复了推理模型输出上限（`max_output_tokens` 默认 32768）、JSON 控制字符宽容解析、多余字段安全剥离、证据来源抓页配额与 `min_evidence_sources` 等问题。
  - 增强：各阶段共用**多层兜底**（阶段专属 → 基础 `llm` → `LLM_SECONDARY_API_KEY` → 可选应急角色 → `DEEPSEEK_OFFICIAL_API_KEY`。新 key 留空则跳过对应层，预算耗尽立即停止，详见 [.env.example](.env.example)）；**瞬时 HTTP/网络错误**在 provider 内按 `llm.max_retries`（默认 2，可用 `LLM_MAX_RETRIES` 覆盖）指数退避并对全部 5xx、408/409/425/429 与超时生效，耗尽后回退基础 `llm`；**HTTP 200 的模型拒绝文本**（中文/英文自然语言拒绝、`message.refusal`、`finish_reason=content_filter`）立即抛 `ModelRefusalError` 回退，不重试、不修复格式；**Tavily** 通用搜索已启用（`research.web_search_provider: "tavily"`、`tavily_search_depth: "basic"`，真实调用 1 次验证通过；免费额度 rpm 100 / 月 1000，未跑完整 Tavily Dry Run）；**DeepSeek 付费搜索**保持最终兜底配置占位（默认关闭；已探测当前中转无可用搜索端点）；Qwen Embedding 最终采用显式 **2560 维**（`embedding.dim: 2560`、`send_dimensions: true`，真实调用验证返回 2560 维）。
  - 收尾与移交：Phase 5 的跨仓库 GitHub Pages 方案、Pages 仓探测结论与 Actions/Secrets 草案已在 Phase 6 实施，最终部署事实见 [`docs/phase6-delivery.md`](docs/phase6-delivery.md)。
- [x] **Phase 6 — 远端仓库、GitHub Actions 与 Horizons 独立发布**（工程化闭环、Cloudflare 部署、真实 OAuth 与反馈入库已完成；未由正式管线发布文章）：
  - 已按授权创建并推送公开代码仓 `Hisou-Tenshi/cognitive-evolution-engine` 与私有状态仓 `Hisou-Tenshi/cognitive-evolution-engine-state`。Actions 的 12 项 Secrets 已配置；`PAGES_REPO_TOKEN`、`PRIVATE_STATE_REPO_TOKEN` 已使用两个最小权限 fine-grained PAT，不再复用临时全权限令牌。根 Pages 仓的 Cloudflare 缓存清理、Worker 的 dispatch / OAuth / 会话凭据也已配置。
  - `.github/workflows/daily-run.yml`：手动 `workflow_dispatch` 默认「真实接口 Dry Run」；`repository_dispatch: daily-run` 接收 Cloudflare 每日触发，缺省不正式发布。正式发布只把站点/公开数据原子推送到 Pages 仓 `horizons/` 子路径；无论成功失败都把私有运行状态推回私有状态仓。`.github/workflows/feedback.yml`：仅接受绑定 `Hisou-Tenshi` 的 `feedback-submitted` 事件，runner 内判分、更新私有理解画像并推送，不写 Pages。
  - `scripts/publish_horizons.py`、`prepare_public_root.py`、`sync_private_state.py`、`github_summary.py` 分别负责 `/horizons/` 原子发布、隔离公开数据根、私有状态同步与脱敏摘要。
  - **Horizons 视觉从零重设计**：全部模板、`static/css/style.css`、`static/js/site.js` 与 `community.js` 独立实现（纸墨/朱砂/观测台设计语言，不复用个人主页或旧临时样式），已发布到 <https://hisoutenshi.uk/horizons/>。部署后修复了资源缓存与反馈 queued 状态文案：静态资源加内容指纹，根 Pages 仓 stamp 脚本跳过 `horizons/`，线上已实际登录并完成反馈提交。
  - `cloudflare/`：零运行时依赖 Worker 已实际部署并启用 UTC `0 20 * * *`（次日北京时间 04:00）Cron、Owner-only GitHub OAuth、反馈与手动运行 dispatch；64 项 Node 测试全过，真实 OAuth 回调、owner 限制与反馈入库均有一个端到端成功样本。**定时触发的首次实际 tick 尚未观测**；已启用配置为下一次北京时间 04:00 触发正式运行。
  - **托管真实 Dry Run**：run [`51582827915`](https://github.com/Hisou-Tenshi/cognitive-evolution-engine/actions/runs/51582827915) 成功（17m50s，20 次 LLM 调用 / 276,503 Token，2 轮修订）；后续 run [`51590846386`](https://github.com/Hisou-Tenshi/cognitive-evolution-engine/actions/runs/51590846386) 暴露正文数学 `}}` 被误判为模板占位符的发布门禁 bug，已修复并通过离线回归及对失败产物的验证，未再付费整跑。全量离线回归 **157 passed**（含分类 v2 与反馈第二补丁）。线上唯一文章是明确标注非正式的反馈验收手写样题，不是正式管线产物。
  - 交付细节、验收证据、密钥清单与剩余边界见 [`docs/phase6-delivery.md`](docs/phase6-delivery.md)；运维交接见 [`docs/phase6-handover.md`](docs/phase6-handover.md)。
- [x] **后续补丁 — 学科分类 v2 与反馈/品牌（2026-12-24）**：
  - 学科分类从 12 门类/77 标签改为 **14 个一级门类/13 个正式门类 113 个固定二级标签 + `buffer_emerging` 兜底缓冲区**；缓冲区 `target_share=0`，选题配重 100% 由前 13 个正式门类均分（各 1/13），缓冲区的待审新标签在学科页与上下文动态显示。旧验收样题与私有画像已一次性迁移；公开/私有历史保留。
  - 私有学习上下文：`profile/learner_profile.json` 仅作 provenance，`scripts/derive_learner_context.py` 通过白名单规范化生成 `profile/learner_context.json`（学习偏好短指令、相关先修假设/兴趣锚点、两轴难度 EWMA）；ZPD/Writer 只读投影，不进入选题/打掌握度分。每篇文章开头增加知识点难度、语言难度两个 1~5 可选刻度，仅两轴齐全时随 JSON 提交并更新私有校准。
  - 作答与品牌：选项每次加载由浏览器 Fisher-Yates 随机重排，默认混合概率下每篇真实同时有单选与多选；答案/解析初始隐藏，只在“查看结果与解析（仅本页）”后由前端纯本地判卷揭示（无需登录、不调用接口、不写仓库），改答案即重新隐藏。Horizons 页眉合并主站鸟居/「全人類の緋想天」与 Horizons 标识、页脚延续主站署名与格言、设置单色 SVG favicon，首页图版 01 全站复用同一内联图版。
  - 模型稳定性补丁（2026-12-25）：瞬时 HTTP/网络错误按 `LLM_MAX_RETRIES` 指数退避后回退基础 `llm`，HTTP 200 拒绝文本立即回退且不重试/不修复；单次 LLM 请求读超时默认由 120 秒提高到 300 秒（长上下文修订输出更稳妥，可用 `LLM_TIMEOUT_SECONDS` 或同名 GitHub secret 覆盖）；`daily-run.yml` 的 `workflow_dispatch` 支持可选 `resume_run_id` / `from_stage`，可从私有状态仓的失败运行断点续跑并跳过已完成阶段；`CandidateValueAssessment` 接受模型平铺评分并规范成嵌套 `scores`，Provider 在严格 JSON 解析失败后窄修复字符串内未转义 ASCII 引号；全局限额为 140 次调用 / 4000000 Token，阶段硬顶总和 **135**（learning_plan **24**、Writer 32、Reviewer 36、修订上限 24），仍为硬预算。2026-12-25 晚补丁把默认修订上限提至 8，并为 `DraftArticle` 增加可选的 `revised_learning_plan` / `revised_teaching_spec`；实际生产续跑发现模型可能对两字段都返回 `null`，导致 Reviewer 一直使用旧计划，因此新增 `PlanAmendment`（仅 learning_plan + teaching_spec）与紧凑重校准：需要修订且 `plan_evidence_calibrated` 未置位时，由写手模型先校准并持久化 `selection_plan.json`，再以新计划送审和修订；重校准计 `learning_plan` 预算阶段；`PlanAmendment` 会把模型超限的三类教学建议列表按上限裁剪并截短过长 bridge_hint，避免因无害列表超长耗尽重试预算（标量/交叉约束仍严格）。`--resume --from-stage write_review` 会接着已有的 `draft_current.json` 与 `review_report.json` 修订，不重跑初稿。真实续跑 `51728137317` 暴露内容修订不收敛：强制重校准已成功并持久化新计划，但 8 轮后 Reviewer 仍报告可操作的 major/minor，且整体重写反复删掉已通过的例子和要点。因此把修订上限扩至 16、Writer/Reviewer 阶段硬顶提至 32/36、全局提至 140 次/4000000 Token，并将修订指令改为外科手术式最小充分修改，保留未受影响原文与已通过要点；Reviewer 内容门禁不放宽。之所以再次上调阶段上限，是续跑 `51731599238` 在第 10 轮修订时并非内容轮次耗尽，而是 `Stage reviewer LLM call ceiling (18) reached`：Reviewer 在模型输出契约修复/回退时每次审查不止消耗一次调用。提升只是审计与修复的调用余量，不绕过任何 Reviewer 拒绝。随后续跑 `51733015522` 在第 12 轮后内容问题已收窄为 2 个 major + 2 个 minor（无 critical，末轮 57 次调用/1,280,388 Token），但仍未通过；把 `max_revision_rounds` 上限由 12 扩至 16 让已有校准、手术式修订与完整审计余量继续收敛，不放宽质量门禁。修复提示词冲突后，`max_revision_rounds` 上限与默认配置统一为 **24**（保留历史状态、预算与门禁，不重置 `revision_count`）。
  - 审查触发的再次校准（第八轮补丁）：受控核对发现即使 `plan_evidence_calibrated=True`，Writer 仍可能对新审查返回 `revised_teaching_spec=null`，而最新审查的 critical/major 内容问题不会稳定出现「教学规格」等字面关键词。因此 `review_requires_plan_recalibration(report)` 用确定性严重度规则：未校准，或内容审查含 critical/major（排除纯 `code_hard_gate`），或 minor 明确指向计划/教学规格时，强制调用一次独立紧凑 `PlanAmendment`，覆盖并持久化 `selection_plan.json` 后再修订；重校准计 `learning_plan` 上限 **24**，11 阶段硬顶总和 **135**，全局 140 次 / 4,000,000 Token 不变。新增回归测试覆盖「已校准后再次审查仍有 major 时继续重校准至多轮」「真实失败快照的风格下关键词缺失也不漏检」「普通 minor 不触发」「纯硬代码门禁不触发」「预算默认值」；未放宽 Reviewer 门禁、未手工修改产物、未重置失败 run 的计数/Token 台账。用户明确要求先修完并做好离线测试，未准备好前不再自动派发付费全量续跑。
  - 该补丁阶段全量 **194 passed**、`ruff check .` 全绿、改动文件 `ruff format --check` 通过、导出 **33 个** Schema；本地浏览器交互 QA 与视觉检查已完成（部署状态见交付文档/最终回复）。真实失败快照确认原 round-16 与 round-17 审查都会触发再次校准；真实调用模型后的内容结果尚未据此宣称通过。
  - 重校准 Schema 缺字段补丁（2026-12-25）：受控续跑的新失败不是内容质量而是 `learning_plan.research_focus:missing`（主模型两次校验失败后触发基础模型回退，当轮及时止损）。`research_focus` 是检索前的计划元数据，研究后不参与检索；现在紧凑 `PlanAmendment` 对模型省略或写成 `null` 的该字段，从替换计划自身的 `core_questions` / `learning_objectives` 确定性派生至少三条（附安全兜底），`causal_chain_sketch` 继续按 Schema 默认空串；显式非法列表、其它缺失/过短字段仍严格报错，不重置或放宽约束。运行时重校准指令也逐字列出 LearningPlan 五个必填字段及 `research_focus` 的 3~8 条 / 4~120 字 / 不重复约束。新增回归测试覆盖省略与 `null` 派生、显式空列表与过短核心论点仍被拒绝、指令字段清单；未调用付费模型宣称修复已通过，下一步须由用户同意后再做受控生产验证。
  - 流式、详细日志与逐字回传（2026-12-25）：默认以 SSE 流式请求 OpenAI 兼容接口（`LLM_STREAM=true`；`LLM_FIRST_TOKEN_TIMEOUT_SECONDS=60` 为首个可见输出上限），逐 chunk 组装 JSON 输出并保留 reasoning/refusal/usage；首字超时会立即中止当前流、指数退避试下一次，耗尽后才回退基础模型。明确不支持流式参数的网关自动退回普通 JSON；中途断开、截断或缺结束标记的可重试失败只保留下一次完整输出，不拼接两个残缺响应，HTTP 200 的拒绝仍立即回退。每次 HTTP 尝试的完整模型回传（含 partial）逐字写入私有 `runs/<run_id>/llm_raw/*.jsonl`，运行级脱敏运维元数据同时进 `runs/<run_id>/engine.log`（0600）与 stderr，不把模型正文写进后者。全量离线回归 **194 passed**；尚未触发真实付费生产验证。
- [ ] **Phase 7 — 正式文章发布与长期运行验收**：尚未由完整正式管线成功发表并验证一篇文章；云端 Cron 已按用户要求配置为正式运行，下一次 04:00 会自动触发，无需也不应为之手动补跑。

## 核心设计原则

1. **LLM 只做语言智能**：数学统计、权重、判分、Schema、向量检索、预算、状态机、Git 与 HTML 渲染全部用确定性代码。
2. **有限循环**：修订默认最多 2 轮，重规划默认最多 1 次，Researcher 固定 3 步流水线，预算耗尽立即停止。
3. **选题与难度完全分离**：用户反馈只影响教学难度与先修桥接（ZPD），绝不参与选题打分或更换学科。
4. **无角色扮演记忆**：只存结构化客观事实与带置信度的推断画像，按任务动态组装 Context。
5. **防蒙对幻觉的客观题反馈**：单选/多选随机，用户可声明“拿不准（大概推断）”、“完全不会（看不懂题干）”或“完全不会（看懂但不会做）”。判分由代码完成；勾“拿不准”即使蒙对也不会提高能力画像数值。
6. **双仓隐私隔离**：公开仓库只放代码与公开文章/知识数据；个人作答记录、理解画像与运行状态存放在独立**私有仓库**中（通过 `CE_PRIVATE_STATE_DIR` 指向公开仓外部的本地目录），日志经过多层脱敏过滤。

## 本地开发快速开始（Phase 6 结束时的可用功能）

环境要求：Python 3.13（已安装 `faiss-cpu` 的虚拟环境，支持 macOS arm64/x86_64 与 Linux）。可使用 `uv` 或标准 `python3.13 -m venv`。

```bash
cd /path/to/cognitive-evolution-engine

# 1. 创建隔离虚拟环境并安装开发依赖（也可以用 python3.13 -m venv .venv 后 pip install -e ".[dev]"）
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
# 若增量安装单个新依赖：uv pip install --python .venv/bin/python "faiss-cpu>=1.11,<2"

# 2. 运行全部测试（全程离线 Mock，不调用任何真实付费 API；当前 194 passed）
.venv/bin/python -m pytest --cov=cognitive_engine --cov-report=term-missing

# 3. 代码风格与静态检查
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .

# 4. 校验配置（不会打印任何密钥）并导出当前全部 JSON Schema（当前 33 个）
.venv/bin/cognitive-engine validate-config
.venv/bin/cognitive-engine export-schemas --output-dir schemas
# 5. Cloudflare Worker 纯 Node 单测（无需 npm install）
(cd cloudflare && node --test)
```

安装后也可直接使用命令行入口 `cognitive-engine`（位于 `.venv/bin/cognitive-engine`）。已开放 CLI 命令：`cognitive-engine run`（默认离线 Mock Dry Run）、`cognitive-engine build-site`、`cognitive-engine serve`、`cognitive-engine feedback submit --file ...`。发布默认 Dry Run 隔离，只有显式 `--no-dry-run` 才会原子写入公开目录。

## 配置、`.env` 与多模型分工基础

- 非密结构化配置：`config/settings.yaml`；受控学科分类：`config/disciplines.yaml`（修改需人工审核）。
- **环境变量集中声明**：`config/env.py` 是非密环境变量覆盖映射与常规密钥变量名的注册表；业务代码不直接调用 `os.getenv`。
- **`.env` 自动加载**：复制 `.env.example` 为 `.env` 后，`load_settings()` 会自动解析并加载（无需手动 `source` 或 `uv run --env-file`）。优先级为 **进程环境变量 > `.env` > `settings.yaml`**；代码或测试中显式传入 `environ={...}` 时完全忽略 `.env` 与宿主环境，保证测试隔离。`.env` 已被 `.gitignore` 忽略。
- **阶段级模型路由（Phase 4 已实现）**：在 `llm.stage_overrides` 下为特定阶段（如 `writer`、`reviewer`）设置独立的 `provider`、`base_url`、`model`、`temperature`（可显式设为 `null` 表示调用时不传 temperature 参数）、`max_output_tokens` 和 `api_key_env`（环境变量**名称**，如 `DEEPSEEK_API_KEY`，禁止在 YAML 中直接写明文 `api_key`）。若覆盖 `base_url` 导致域名 host 与默认不同，必须显式指定 `api_key_env` 且该环境变量已设置，否则抛 `ConfigError`，杜绝把默认 Key 发到另一家服务。
- **按 Agent 的扁平环境变量（`.env.example` 已列全）**：`EXPLORER_*`、`PLANNER_*`、`ZPD_*`、`RESEARCHER_*`、`WRITER_*`、`REVIEWER_*`、`KNOWLEDGE_UPDATER_*`，每组支持 `PROVIDER` / `BASE_URL` / `MODEL` / `API_KEY` / `TEMPERATURE` / `MAX_OUTPUT_TOKENS`，会自动映射到对应 `llm.stage_overrides.<role>`；空值忽略，只填 `API_KEY` 时复用默认端点与模型。`API_KEY` 的密钥值只留在环境映射，写入配置的只有变量名 `api_key_env`；`.github/workflows/daily-run.yml` 已透传同名可选 GitHub Secrets（未创建时为空、自动忽略）。
- 密钥一律使用 Pydantic `SecretStr` 封装，序列化/日志/repr 均不输出明文，同时自动注册进日志脱敏过滤器。

## Writer 随文图解与 Commons 配图

借鉴 [OpenAI 的 Intelligent UI](https://openai.com/index/how-we-built-intelligent-ui/) 中模型决定内容与位置、后端解析组件并处理检索的设计。Writer 在 Markdown 的独立段落写 `[[visual:flow]]`，在 `DraftArticle.visuals` 给出同名对象。[Writer 提示词](config/prompts/writer.md) 包含示例。每篇可用 0–4 幅，标记不计入正文长度，旧文章可省略此字段。

- `steps` 讲过程，`compare` 做对照，`bars` 对比同单位非负数值，`explore` 让读者切换离散情境。图解引用正文已引用的来源，Reviewer 一并审查。Markdown 消毒后由 [Jinja 模板](templates/_visual.html) 转义并生成 HTML。交互由本地脚本实现，关闭脚本或打印时全部展开。
- `commons` 只接收图位、主体标题和公开检索词，每篇至多两次。比如 `{"id":"moon","kind":"commons","title":"月食","query":"lunar eclipse"}`。在本地 `.env` 与日更仓 Actions Secrets 中配置 `WIKIMEDIA_KEY`（客户端 ID）和 `WIKIMEDIA_SECRET`，应用须启用 [OAuth 2.0 Client credentials](https://www.mediawiki.org/wiki/Wikimedia_APIs/Authentication#Client_credentials_flow)。凭据不交给模型。
- 通过审稿后，[后端](src/cognitive_engine/research/commons.py) 向 Meta 换取一次临时令牌，按 [API 规范](https://www.mediawiki.org/wiki/API:Etiquette) 携带可联系的 User-Agent 和 `maxlag=5`，串行查询 Commons 文件命名空间，每次最多查 8 个候选。缺凭据、离线模拟或无合适结果时移除图位，认证失败、超时或限流时停止本批检索。重建静态站不重新联网检索。
- 依据 [Imageinfo](https://www.mediawiki.org/wiki/API:Imageinfo) 读取缩略图地址及许可元数据，筛选文件名与检索词匹配的 JPEG、PNG、WebP。仅接受作者明确、无已知限制标记且通过许可检查的公有领域、CC0、CC BY 和 CC BY-SA（2.0、2.5、3.0、4.0 通用版本）。图注链接文件说明页与许可，展示作者、指定署名和来源。图像沿用原许可，本站正文条款不覆盖第三方作品。
- 图片文件不入库。公开文章仅保存图解数据、远程链接与必要元数据。读者浏览器直接向 Wikimedia 请求缩略图，不发送来源页地址。Commons [允许外链但不推荐](https://commons.wikimedia.org/wiki/Commons:Reusing_content_outside_Wikimedia/technical#Hotlinking)，文件可能变更或失效。自动筛选无法鉴定画面或保证权属，重要用途应按[复用指引](https://commons.wikimedia.org/wiki/Commons:Reusing_content_outside_Wikimedia)核对原文件、署名要求及其他权利。

## 私有状态目录约束

个人反馈与运行状态存放于私有仓库/私有本地目录。配置 `CE_PRIVATE_STATE_DIR` 时，路径解析后**必须位于公开仓库工作区之外**（否则加载配置或写入反馈时拒绝执行，防止隐私数据混入公开仓库）。反馈记录与画像文件权限固定为 `0o600`。

## 许可证

本仓库的**代码与工程实现**以 **GNU Affero General Public License v3.0（AGPL-3.0）** 授权开源（见 `LICENSE`；包元数据 `pyproject.toml` 声明为 `AGPL-3.0-only`）。随站本地 vendor 的 KaTeX 遵循其自身 MIT 许可证并附带许可证文本；随站分发的字体遵循各自 SIL OFL 许可证。

发布到主站 `https://hisoutenshi.uk/horizons/` 的网页服务与原创非代码文章正文同时受主站网站政策约束：代码仍为 AGPL，而维护者拥有权利的**网站原创文本保留所有权利（All Rights Reserved）**，仅授予有限浏览/普通链接/独立用户即时会话阅读与法定例外权限，并附加改编自 [the-shop/mitnc](https://github.com/the-shop/mitnc)（MITNC-1.1，NC 指 **No Capture** 而非 NonCommercial）的 No Capture 条款。修订只向前生效，不追溯撤销已不可撤销授予的权利或第三方许可。

- [主站服务条款](https://hisoutenshi.uk/terms-and-conditions/)（泛化覆盖 `hisoutenshi.uk` 全部现有及未来子域名与所有现有及未来文件夹/路径）
- [主站隐私政策](https://hisoutenshi.uk/privacy-policy/)（含 `/horizons/` 静态分发、Worker 会话检查、GitHub OAuth Cookie 与私有学习档案存储说明）
- [网站文本内容条款（ARR + No Capture）](https://hisoutenshi.uk/terms-and-conditions/#content-license)（英文控制文本亦见主仓 `CONTENT-LICENSE.md`）
