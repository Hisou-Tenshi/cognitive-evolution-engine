# Cognitive Evolution Engine — 架构设计文档（修订稿 v1.2）

> 反馈机制已更新。下文的出题、判卷与题目审校描述仅作历史记录。现行版本见[读后问卷与学习者画像](../README.md#读后问卷与学习者画像)及 [v2 提交格式](../schemas/survey_submission.schema.json)。

> 状态：已确认并分阶段实现中（Phase 0~3 已完成，Phase 4 待授权）
> 适用 Python 版本：3.13（锁定 `>=3.13,<3.14`）
> 许可证：AGPL-3.0（公开仓库）
> 关联文档：`docs/data-schemas-draft.md`（数据实体与 JSON Schema v1.3）

> **v1.2 变更要点（Phase 3 授权时确认的三项调整 + 配置加载增强）**：
> 1. **向量数据库改为 FAISS + SQLite**：SQLite（`data/embeddings/embeddings.sqlite`）作为持久事实源保存 L2 归一化 float32 向量 BLOB 与元数据；每个命名空间一个 FAISS 文件（`IndexIDMap2(IndexFlatIP)`，精确内积即余弦相似度）；`manifest.json` 升级 `format_version=2`、`backend="faiss_sqlite"`，带 `revision` 一致性校验与损坏自动从 SQLite 重建自愈。原 `vectors/<namespace>.json` 六位小数浮点数组方案废弃。
> 2. **取消运行时 `Mistake Explainer` LLM 调用与 `mistake_explainer.md` Prompt**：错题/作答讲解改为**出题阶段由 Writer 一次性预生成**（`Option.note`、`Option.misconception`、`Question.explanation`）并固化进公开 `Article`；反馈后由 `feedback/explain.py` **纯代码组装呈现**，零额外 LLM 调用。
> 3. **`.env` 自动加载与按阶段独立模型路由（Phase 4 多供应商分工的配置基础）**：`load_settings()` 默认自动读取项目根 `.env`（优先级：进程环境变量 > `.env` > `settings.yaml`；显式传 `environ` 完全隔离 `.env`）。`llm.stage_overrides` 升级为 `LLMStageOverride`（支持 `provider`、`base_url`、`model`、`temperature`、`api_key_env` 五项；禁止直接写明文 `api_key`；覆盖 `base_url` 导致 host 变化时必须显式指定 `api_key_env`，防止把默认 Key 发给另一家主机）。当前 `.env` 使用 DeepSeek（OpenAI 兼容中转）作临时全覆盖 LLM、Qwen 作 Embedding；各 Agent 独立供应商/模型分工在 **Phase 4** 完整接入。

---

## 0. 已确认决策与对任务书原文的调整

| 项目 | 用户已确认决策 | 对任务书默认设计的影响 |
|---|---|---|
| 本地目录 / 远端仓库名 | `/Users/page/Documents/GitHub/cognitive-evolution-engine`；公开远端仓库名 `cognitive-evolution-engine` | Python 包名 `cognitive_engine`（`src/` 布局） |
| 公开仓库可见性与许可证 | GitHub 公开仓库（Public），AGPL-3.0 | Phase 2 放入标准 `LICENSE`；本地 vendor 的 KaTeX 附带其 MIT LICENSE 声明 |
| Git 署名 | 沿用全局 `緋想天子 <97383295+Hisou-Tenshi@users.noreply.github.com>` | 不修改仓库级或全局 Git 署名配置 |
| GitHub Pages | **不配置 GitHub Pages，仅做本地服务器渲染验证** | 流程末端改为 `本地静态站点 site/`；由本地 HTTP 服务器预览与脚本验证。保留 `site.base_url` / `site.domain` 配置字段供未来扩展但不部署 Pages |
| 建仓时机 | **延迟建库**（公开仓库与下述私有仓库均延迟创建） | Phase 2 仅本地创建目录、`git init`、写 `LICENSE`（可选本地提交）。公开仓库与私有仓库的实际 GitHub 远端创建推迟到 **Phase 6** 经用户最终确认后执行；Phase 7 试运行前完成建仓与 Secrets 配置 |
| 隐私数据存储与 CI 同步 | **隐私数据存放于额外新建的私有仓库**，通过 Token 读取到 Actions 环境内；**Actions 日志不流出具体隐私信息内容** | 新增双仓库模型：公开仓库存放代码、配置、客观知识与文章产物；私有仓库（建议名 `cognitive-evolution-engine-state`，Private）存放 `feedback/`（作答记录与画像）与 `runtime/`（运行状态、Context、阶段产物与日志）。Actions 使用最小权限 Fine-grained PAT（Secret：`PRIVATE_STATE_TOKEN`）检出私有仓库，配合多层日志脱敏机制（见 §13） |
| 用户反馈题型与防蒙机制 | **改用客观题（单选 / 多选随机）而非主观题，可多出题以降低回答成本；每题允许勾选“拿不准（大概推断）”或“完全不会（看不懂题干 / 看懂但不会做）”，防止乱猜蒙对造成能力幻觉** | 取代原“固定三道主观题 + LLM 判答案质量”设计：默认目标 **6 题**（代码校验范围 4~8 题，可配）；题型由代码按概率随机分配；**对错判定与画像更新全部由固定代码完成（默认反馈链路零 LLM 评分）**；引入四态 `confidence_state` 与差异化权重矩阵（见 §10），蒙对绝不涨掌握度 |
| 选题与难度分离边界 | **同意** v1.0 边界方案 | ZPD 只产出 `TeachingSpec`（怎么教），不参与选题打分，不因难易淘汰候选；最多 1 次顺位重规划仅由“实质重复 / 标签非法 / 可靠来源不足”触发 |
| 数学公式 KaTeX | **同意本地 vendor** | KaTeX 核心静态资源放入 `static/vendor/katex/`（附 MIT LICENSE），离线本地服务器完整渲染公式 |
| 向量数据库（Phase 3 调整） | **FAISS + SQLite** | SQLite `embeddings.sqlite` 存向量 BLOB 与映射（持久事实源），FAISS `IndexIDMap2(IndexFlatIP)` 每命名空间一文件加速检索；损坏自动从 SQLite 重建 |
| 错题讲解生成时机（Phase 3 调整） | **出题阶段预生成讲解，不额外调用 LLM 讲错题** | 取消 `Mistake Explainer` Agent 与运行时 `feedback explain` LLM 调用；Writer 出题时写齐 `note`/`misconception`/`explanation`，反馈后纯代码组装讲解 |
| LLM 与 Embedding 模型配置（Phase 3 确认） | `.env` 已配 DeepSeek（临时全覆盖 LLM）与 Qwen（Embedding）；**Phase 4 按不同调用分别配置不同供应商/模型** | `load_settings` 自动加载 `.env`；`LLMStageOverride` 支持按阶段覆盖 `provider/base_url/model/temperature/api_key_env`，跨 host 强制独立 Key 环境变量 |

---

## 1. 最高优先级设计原则落地

1. **LLM 只负责语言智能**：统计、权重公式、标签合法性、Schema 校验、Embedding 调用与检索、**客观题判分与置信度计算**、预算与重试、文件与 Git、HTML 渲染、状态机与原子提交全部由固定 Python 代码完成。LLM 从不直接读写文件，也不直接修改持久化 JSON。
2. **有限循环 Agent**：日更主流程为**固定 DAG + 严格有界循环**：
   - Writer ↔ Reviewer 修订环：默认最多 **24 轮修订**（初稿 1 次 + 修订 ≤ 24 次，Reviewer 审核 ≤ 25 次）；Writer 可在修订时以可选字段提交 LearningPlan / TeachingSpec 修正案。需要修订且计划尚未校准（`plan_evidence_calibrated` 未置位）时，修订前用独立的紧凑 `PlanAmendment` 做证据重校准并持久化；即使已校准，若最新内容审查出现 critical/major，或 minor 明确指向计划/教学规格冲突（且不是纯代码硬门禁），仍强制重新做一次紧凑重校准，再让 Writer 修订、Reviewer 使用新版本。
   - Planner 重新规划：默认最多 **1 次**（运行最多依次尝试 2 个主题）。
   - Researcher：固定 **3 步流水线**（生成检索计划 → 代码限量检索/抓取/核验 → LLM 综合证据库），**不用自由 ReAct 循环**。
   - 所有 LLM 调用均有单次超时、有限重试、输出 Token 上限与阶段调用次数上限。
3. **不建立角色扮演式记忆**：无人物日记、无聊天历史。只维护结构化客观事实与带置信度的系统推断（`DomainProfile`）。Context 是临时工作集，归档在私有仓库供审计恢复，不作为聊天历史回灌。
4. **选题与难度完全分离（物理目录 + 签名隔离）**：
   - `selection/` 包不接收、不 import `DomainProfile`、`FeedbackRecord` 或 `TeachingSpec`。
   - 选题只由学科长短期覆盖、历史主题重复度、知识/跨学科/新颖性价值与四种探索模式平衡决定。
   - 反馈与 DomainProfile **只流向 ZPD 评估与 TeachingSpec**（讲解深浅、先修桥接、直觉案例比重、题干与术语表述清晰度），绝不改变选题结果。
5. **以博物科普讲清理解为目标**：读者聪明、好奇但不是同行；让事物或现象当主角，从可感的切口出发讲清机制、因果与边界，并考察理解与迁移。来源服务准确而非炫耀查证，数据只取能改变理解的；严禁文献综述、拼接摘要、按论文时间线罗列或堆砌实验数据与统计指标。Reviewer 把关 + 代码硬门禁双重约束。
6. **隐私最小暴露面（新增架构原则）**：个人作答、能力画像、运行上下文只写入私有状态目录/私有仓库；公开仓库工作区内不驻留私有 Git 仓库数据文件，所有跨仓提交只走**显式路径白名单**；终端与 Actions 日志只输出白名单指标与公开 ID。

---

## 2. 固定代码与 LLM 职责边界（权威对照表 v1.1）

| 工作项 | 执行者 | 实现位置 / 机制 | 说明与防越权约束 |
|---|---|---|---|
| 数据结构与 Schema 校验 | 固定代码 | `schemas/`（Pydantic v2）+ `jsonschema` | `extra="forbid"`；导出 Draft 2020-12 JSON Schema；LLM 输出与落盘 JSON 双重校验 |
| 学科分类维护与标签合法性 | 固定代码 | `selection/taxonomy.py` | 受控 `Discipline` / `Subdiscipline` 存在性、父子归属校验；多标签权重归一 |
| Keyword 规范化与别名合并 | 固定代码 + LLM 确认近义 | `selection/keywords.py` + `knowledge/apply.py` | NFKC 规范化、别名表精确映射由代码做；近义词归并由 LLM 提议、代码查重无冲突后执行 |
| 历史文章与学科分布统计 | 固定代码 | `selection/coverage.py` | 多标签分数分摊、长期与近期窗口、4 种探索模式分布 |
| 选题权重与候选排序数学 | 固定代码 | `selection/scoring.py` | 唯一公式文件，权重来自配置，代码校验非负且和为 1 |
| Embedding 调用、向量库与相似度 | 固定代码 | `retrieval/` + `EmbeddingProvider` | `text_hash` 增量缓存、模型指纹一致性检查、余弦 Top-K |
| 历史主题召回与去重初筛 | 固定代码 | `retrieval/dedup.py` | 四命名空间召回 Top-K 组成送审包；**绝不凭相似度直接删候选** |
| 判断候选是否实质性重复 | **LLM** | 批量判重调用（`planner.md`） | 输出 5 类重复类别；代码将 `fully_covered` 等映射为 `exclude` 或保留角度约束 |
| 提出候选主题与探索线索 | **LLM** | `Explorer`（`explorer.md`） | 输入学科统计、模式配额、近期主题与锚点，输出候选列表 |
| 评估知识价值 / 跨学科价值 / 新颖性 | **LLM** | 批量价值评估（`planner.md`） | 批量输出 [0,1] 分值；代码做 Schema 校验 |
| ZPD 判断与教学难度建议 | **LLM 判断 + 代码约束封装** | `ZPD Assessor` + `knowledge/zpd.py` | LLM 结合锚点/先修/画像摘要给六维建议；代码做冷启动与低置信度上限约束生成 `TeachingSpec` |
| 文章 ID、日期、路径、URL 与选项乱序 | 固定代码 | `utils/ids.py`, `utils/time.py` | `article_id`、URL 代码生成；**选择题选项顺序由代码用确定性随机种子打乱**，防止正确答案位置偏差 |
| 任务顺序、预算、重试、异常与状态机 | 固定代码 | `core/` | DAG 编排、BudgetGuard 预检、有限重试、6 态状态机与事件日志 |
| Researcher 检索式与资料综合 | **LLM** | `researcher.md`（第 1、3 步） | 步骤①出检索词，步骤③从代码抓取并核验的限量材料提炼 `ResearchDossier` |
| 网页/论文检索执行与 URL/DOI 核验 | 固定代码 | `research/` | OpenAlex / Crossref 免费接口 + 受控抓取；Crossref 覆盖权威书目元数据防编造 |
| 撰写科普文章与客观选择题（含预生成解析） | **LLM** | `Writer`（`writer.md`） | 按代码给的 `question_plan`（题量、题型、能力维度）产出正文与客观题，**出题时一次性写好每个选项的 `note`/`misconception` 与整题 `explanation`**；不得编造来源 |
| 审核文章、审核客观题质量与目标对齐 | **LLM** | `Reviewer`（`reviewer.md`） | 输出 `ReviewReport`；代码对严重问题与“文献综述化”有强制否决覆盖权 |
| 文章与题目硬门禁（题量、题型、选项数、正误项约束、引用存在） | 固定代码 | `publishing/gates.py` | 单选必须 4 选 1 且仅 1 个正确项；多选 4~5 项且正确项 2~(N-1) 个（防全选投机）；选项文本不重复 |
| 总结新文章带来的知识状态变化 | **LLM 提议 + 代码 Apply** | `Knowledge Updater` + `knowledge/apply.py` | LLM 出 `KnowledgeDelta`；代码做 ID 映射、去重、先修图无环检查后事务性落盘 |
| **客观题判分（单/多选正误）** | **固定代码（不再交 LLM）** | `feedback/grading.py` | 直接对比用户 `selected_option_ids` 与 Article 存储的 `correct_option_ids`，**不相信前端传来的任何正误字段** |
| **用户信心状态解释与画像权重更新** | **固定代码** | `feedback/update.py` | 按四态 `confidence_state` 权重矩阵执行 Beta 更新；`guessing` 与未作答与看不懂题干绝不增加掌握度（见 §10.3） |
| **干扰项误区归因与错题讲解呈现** | **固定代码（讲解文本在出题时已由 Writer 预生成，反馈阶段零 LLM）** | `feedback/update.py` + `feedback/explain.py` | 选错某干扰项 → 代码取该项出题时撰写的 `misconception`/`note` 记入误区；用户提交反馈后代码直接拼装 `build_pre_generated_review`（含正确解析、所选干扰项误区、整题总结），**绝不改画像数值、不调 LLM** |
| 日志隐私脱敏与双仓同步安全 | 固定代码 | `utils/logging.py`, `core/privacy.py`, `utils/subprocess_utils.py`, `core/state_sync.py` | 白名单日志 API + 敏感串动态过滤 + 子进程强制捕获输出过滤 + 私有仓白名单提交 |

---

## 3. 完整架构图

### 3.1 分层组件与双仓库架构

```mermaid
flowchart TB
    subgraph Entry["入口与自动化层"]
        CLI["CLI (argparse)<br/>run / build-site / serve / feedback / validate"]
        GHA["GitHub Actions (Phase 6)<br/>默认手动 workflow_dispatch + dry_run=true<br/>schedule 默认停用；不经 Pages"]
        USER["本地浏览器阅读 + 客观题勾选<br/>（原生 HTML/JS 本地静态页）"]
    end

    subgraph Core["core/ — 确定性编排与运行治理"]
        CFG["配置加载<br/>settings.yaml / disciplines.yaml / env.py"]
        PIPE["Pipeline 有限 DAG 编排<br/>独立恢复 / input_hash 失效传播"]
        STATE["状态机与对账恢复<br/>RunState / StageState（存私有侧）"]
        BUD["BudgetGuard<br/>Token / 费用 / 调用次数预检"]
        CTX["Context Assembly<br/>阶段最小工作集 + 字符预算"]
        PRIV["PrivacyGuard<br/>日志白名单字段 / 敏感串过滤 / 子进程输出过滤"]
    end

    subgraph Agents["agents/ — 有限语言智能阶段（不含客观判分）"]
        EXP["Explorer / 候选生成"]
        EVA["批量价值评估与判重"]
        PLN["Planner LearningPlan<br/>最多 1 次顺位重规划"]
        ZPD["ZPD Assessor"]
        RES["Researcher（固定 3 步）"]
        WRI["Writer（含客观题，≤2 轮修订）"]
        REV["Reviewer"]
        KUP["Knowledge Updater（输出 Delta）"]
    end

    subgraph Det["确定性领域服务"]
        SEL["selection/（禁读 DomainProfile）"]
        KN["knowledge/（知识图谱与 Delta Apply / ZPD）"]
        RET["retrieval/（4 类向量与召回）"]
        FDB["feedback/<br/>客观判分 grading.py / 权重矩阵 update.py<br/>私有仓幂等落盘 store.py"]
        RSH["research/（OpenAlex / Crossref / 抓取 / DOI·URL 核验）"]
    end

    subgraph Providers["providers/ — 可插拔接口"]
        LLMP["LLMProvider（OpenAI 兼容 httpx / Mock）"]
        EMBP["EmbeddingProvider（独立配置 / Mock）"]
        SRCP["SearchProvider（默认免费源 / 可选搜索 Key）"]
    end

    subgraph PublicRepo["公开仓库 cognitive-evolution-engine（AGPL-3.0 Public）"]
        D_ART["data/articles/（客观文章记录，无个人答案）"]
        D_KNW["data/knowledge/（概念/理论/关键词/Delta）"]
        D_EXP["data/exploration/（覆盖/候选池/排除记录）"]
        D_EBD["data/embeddings/（FAISS + SQLite 四命名空间索引）"]
        SITE["site/（静态 HTML + 本地 vendor KaTeX）"]
    end

    subgraph PrivateRepo["私有仓库 cognitive-evolution-engine-state（Private，独立目录）"]
        D_FDB["feedback/（作答记录 + DomainProfile 推断画像）"]
        D_RUN["runtime/（RunState / artifacts / Context / JSONL 日志）"]
    end

    subgraph Pub["publishing/ — 渲染与原子发布"]
        GATE["硬门禁 + Schema + 交叉引用 + 选项结构校验"]
        RND["Jinja2 + Markdown(arithmatex) + nh3"]
        ATM["AtomicPublisher<br/>公开 5 目录两步 rename + Journal 回滚"]
        SRV["本地只读 HTTP 服务器 (CLI serve)"]
    end

    CLI --> PIPE
    GHA --> PIPE
    PIPE --> CFG & STATE & BUD & CTX & PRIV
    PIPE --> Agents
    Agents --> LLMP
    RET --> EMBP
    RSH --> SRCP

    CTX --> D_ART & D_KNW & D_EXP & D_FDB
    SEL --> D_ART & D_EXP
    KN --> D_KNW
    RET --> D_EBD

    WRI --> REV --> GATE --> RND --> ATM --> SITE
    KN --> D_ART & D_KNW & D_EXP
    ATM --> SITE --> SRV --> USER
    USER -. "导出/复制客观题反馈 JSON" .-> CLI
    CLI --> FDB
    FDB --> D_FDB
    STATE --> D_RUN
    FDB -. "纯代码读取预生成解析组装错题讲解" .-> USER
```

### 3.2 每日主流程（严格有限执行）

```text
Daily Trigger（本地手动 / 授权后的 Actions）
  │  0. 启动恢复自检 + 文件锁 + 公开文章表对账（今日已发布 → status=skipped；若私有 RunState 中断在提交后则自动补偿为 completed）
  ▼
Load Configuration → 加载私有画像与运行状态 + 公开知识状态 → Context Assembly
  ▼
[1] Exploration Planning（代码算欠覆盖与 4 模式配额；LLM Explorer 提探索线索）
  ▼
[2] Topic Candidate Generation（LLM 生成默认 10 个候选；代码过滤非法标签）
  ▼
[3] Candidate Value Assessment（LLM 批量评 knowledge_value / interdisciplinary_value / novelty_value）
  ▼
[4] Deterministic Topic Scoring（代码算 exploration_score 并降序排列）★ 输入不含 DomainProfile / Feedback
  ▼
[5] Historical Similarity Retrieval & Dedup Judgment（代码四库召回 → LLM 判 5 类重复 → 代码标记 exclude/eligible）
  │   └─ eligible 为空且 replan_count < 1 → 允许补 1 次候选规划；仍为空 → status=failed
  ▼
[6] ZPD Assessment（对排序前 zpd_top_k=3 个候选）
  │   代码组装 DomainProfile 摘要（μ、置信度 C、直觉不稳信号 guessing 比例、题干晦涩信号 unreadable 比例、通用误区）
  │   LLM 给六维建议 → 代码封装 TeachingSpec（不改 exploration_score，不因难易淘汰候选）
  ▼
[7] Topic Selection & Learning Plan（代码选 eligible 第一名 → 生成 article_id；LLM Planner 生成教学目标）
  ▼
[8] Research & Evidence Collection（固定 3 步：LLM 检索计划 → 代码限量检索/抓取/DOI·URL 核验 → LLM 出 ResearchDossier）
  │   代码核验最低来源数；不足且 replan_count < 1 → 顺位递补下一位候选重跑 [6]~[8]（仅 1 次）；再失败 → status=failed
  ▼
[9] Question Plan + Article Writing & Review（有界修订闭环）
  │   代码生成 question_plan（默认目标 6 题，范围 4~8 题；保证 concept/mechanism/transfer 全覆盖；按概率随机分配单/多选）
  │   Write(初稿) → 代码硬门禁（含客观题结构门禁）→ Review(初稿)
  │   循环 ≤ max_revision_rounds(=24) 轮修订，直到 pass 或额度耗尽 → 未通过按 on_exhausted（默认 abort → failed）
  │   定稿后代码对每题 options 顺序做确定性乱序（保持 option_id 与 correct_option_ids 绑定）
  ▼
[10] Knowledge Update（LLM 提议 KnowledgeDelta，代码在内存暂存 Apply 结果）
  ▼
[11] Schema Validation & Staging Build（构建公开侧 5 目录新版本 + 新 Embedding；私有侧阶段产物原子写入私有目录）
  │   全量 Schema、交叉引用、客观题正误约束、内部链接完整性校验
  ▼
[12] Atomic Publication（公开侧 5 目录两步 rename + Journal 原子提交）
  │   任何失败 → 公开侧回滚或零改动，status=failed
  │   提交成功 → 原子写私有侧 RunState=completed（若中途崩溃，下次启动凭公开 Article.run_id 对账恢复）
  ▼
[13] Run Finalize（白名单 git add 提交公开产物；私有目录单独提交推送私有仓；本地只读服务器渲染验证）
```

### 3.3 独立的用户反馈流程（客观题 + 双难度刻度 + 把握度声明，默认零 LLM）

```text
用户在本地静态文章页作答（读完正文后进入客观检验题区）：
  - 开头可选两个 1~5 难度刻度：本文章的选题知识点难度、讲解语言难度；各为互斥 radio，
    只有两项都填才进入反馈 JSON，填了一项不会静默当作完整信号
  - 每题选选项（单选用 radio / 多选用 checkbox），也可留空表示未作答
  - 选项展示顺序在每次加载页面时用浏览器侧 Fisher-Yates 随机打乱；稳定 option_id 不变，
    页面选项字母、逐项解析的字母与顺序同步重算
  - 每题四选一信心标记 confidence_state（互斥 radio，默认 sure）：
      sure（正常作答 / 按理解作答）
      guessing（拿不准：半会不会、大概推断的选项）
      unknown_unreadable（完全不会：看不懂题干表述）
      unknown_unsolvable（完全不会：看懂了但不会做）
  - 答案与逐项解析节点初始 hidden；作答后点击“查看结果与解析（仅本页）”，由原生 JS 本地判卷，
    揭示所有题的正确选项、逐项理由与整题解析；未作答显式标“不计分”，完全不会不计分。
    改选项或把握度会立即隐藏结果，需重新查看。该检查不请求任何接口、不需要登录、不上传、
    不写入仓库，与“提交反馈”严格区分
  - 点击“导出反馈 JSON”/“复制反馈 JSON”，或登录后点击社区提交按钮。前端只收集
    question_id / confidence_state / selected_option_ids 与（完整的）difficulty_ratings
  ▼
提交（本地判卷 ≠ 提交）：A. CLI；B. 社区登录后的受控工作流入库
CLI: python -m cognitive_engine feedback submit --file feedback.json
  │
  ├─ 1. 代码校验：Article 存在、question_id 属于本文、selected_option_ids 属于该题选项、
  │       单选题最多 1 个选项、confidence_state 枚举合法；difficulty_ratings 可选，但出现时
  │       knowledge_difficulty 与 language_difficulty 均为 1~5 整数；按作答内容哈希幂等去重
  ├─ 2. 代码客观判分 grading.py（以存储的 correct_option_ids 为准）：
  │       单选：选中项 ∈ correct_option_ids 且仅一个 → 对(1)，否则错(0)
  │       多选：选中集合 == 正确集合 → 对(1)，否则错(0)（默认全对得分，防全选投机）
  ├─ 3. 代码按 confidence_state 应用权重矩阵（见 §10.3）更新私有 DomainProfile；
  │       若带完整的 difficulty_ratings，再按文章各学科覆盖权重做 EWMA，更新私有
  │       profile/learner_context.json 的难度校准；残缺自评不入库
  ├─ 4. 单文件原子写私有 feedback/domain_profiles.json、feedback/records/<feedback_id>.json，
  │       以及（有完整自评时）profile/learner_context.json
  ├─ 5. 向用户输出客观判分摘要与出题时预生成的逐项解析/误区/整题总结；零 LLM 调用
  └─ 6. 按配置将私有 feedback/ 与 profile/ 提交并推送到远端私有仓
```

社区提交路径：前端仅调用 Cloudflare Worker 的受限 API（Worker 持有 GitHub OAuth App 的会话密钥）；Owner 登录后，提交写入受保护的队列并 `repository_dispatch` 私有 `feedback.yml` 工作流，由工作流下载队列、校验来源、写入私有仓并推送。队列条目在被工作流消费前不是已入库记录；前端对 202 排队与 201 直接完成使用不同提示。Worker 的完整权限令牌不出现在浏览器或静态站点中。

---

## 4. 目录结构
---

## 4. 目录结构与模块职责

调整说明（相对 v1.0 与 v1.1）：
- 客观题判分完全由代码完成，不需要 `feedback_assessor.md`；v1.1 曾预留可选的 `mistake_explainer.md`，**v1.2 已按用户决定彻底取消运行时 Mistake Explainer LLM 调用与对应 Prompt/Agent**，讲解改由出题阶段预生成、反馈阶段代码组装。Prompt 目录仅保留 7 个核心工作流 Prompt（`explorer` / `planner` / `zpd_assessor` / `researcher` / `writer` / `reviewer` / `knowledge_updater`）。
- `feedback/` 包新增 **`grading.py`**（纯代码客观判分）与 **`plan.py`**（或放在 `selection` 之外独立 `assessment/`？放 `feedback/plan.py` 或 `knowledge/question_plan.py`：题量与题型随机计划属于“出题教学目标”，放在 `knowledge/question_plan.py` 供 Writer 阶段调用；反馈目录保持纯反馈处理）。
- 新增 **`core/privacy.py`**（日志敏感串注册表与白名单指标校验）与 **`core/state_sync.py`**（私有仓库同步与跨仓状态对账恢复）、**`utils/subprocess_utils.py`**（所有子进程统一 `capture_output` + 脱敏包装器）。
- 持久化目录在**代码逻辑路径**与**物理根目录**上分离：
  - 逻辑 `public_data`：默认 `<公开仓库>/data/`（含 `articles/`、`knowledge/`、`exploration/`、`embeddings/`）；
  - 逻辑 `private_data`：由 `private_state.dir` / 环境变量 `CE_PRIVATE_STATE_DIR` 指向的独立私有目录（**禁止默认指向公开仓库内部的子目录**；若检测到 `private_data_dir` 位于 `public_repo` 工作区内部，代码仅允许在 CI 特殊路径且强制校验 `.git/info/exclude` 与白名单提交保护，否则启动报错防止隐私落进公开仓）。

```text
cognitive-evolution-engine/                  # 公开仓库（代码 + 公开客观数据 + 静态站）
├── .github/workflows/daily-run.yml          # 测试 + 私有仓检出 + 脱敏运行 + 白名单提交；默认手动 dry_run
├── config/
│   ├── settings.yaml
│   ├── disciplines.yaml
│   ├── env.py
│   └── prompts/
│       ├── explorer.md
│       ├── planner.md
│       ├── zpd_assessor.md
│       ├── researcher.md
│       ├── writer.md
│       ├── reviewer.md
│       └── knowledge_updater.md
├── data/                                    # 公开数据（仅客观事实与公开知识状态）
│   ├── articles/                            # index.json + <article_id>.json（含客观题题干/选项/正误ID/预生成解析）
│   ├── knowledge/                           # concepts.json, theories.json, keywords.json, deltas/
│   ├── exploration/                         # state.json, candidates.json
│   └── embeddings/                          # manifest.json, embeddings.sqlite, <namespace>.faiss（4 个）
├── schemas/                                 # 代码导出的 JSON Schema 文件（当前 33 个）
├── docs/
├── src/cognitive_engine/
│   ├── cli.py                               # run / build-site / serve / feedback(submit, review, list) / validate / export-schemas（Phase 4/5 补齐子命令）
│   ├── agents/                              # explorer, planner, zpd_assessor, researcher, writer, reviewer, knowledge_updater（+ base.py，Phase 4 实现）
│   ├── core/
│   │   ├── config.py, pipeline.py, state.py, budget.py, context.py, retry.py, errors.py
│   │   ├── privacy.py                       # PrivacyGuard：白名单日志指标、敏感串注册与替换、URL token 清洗
│   │   └── state_sync.py                    # 私有仓目录读写协调、跨仓对账恢复、私有仓 git 同步
│   ├── schemas/                             # common, taxonomy, article, knowledge, difficulty, feedback, learner, review, runtime
│   ├── providers/                           # base.py, openai_compatible.py, mock.py
│   ├── retrieval/                           # store.py, similarity.py, service.py, dedup.py
│   ├── selection/                           # taxonomy.py, keywords.py, coverage.py, scoring.py, policy.py（禁引用 feedback）
│   ├── knowledge/                           # store.py, graph.py, apply.py, zpd.py, question_plan.py（题型/维度随机计划）
│   ├── feedback/                            # store.py（私有侧读写）, grading.py（客观判分）, explain.py（预生成讲解代码组装）, update.py（权重矩阵与 Beta 更新）, learner_profile.py（私有学习背景清洗/难度 EWMA/教学提示）
│   ├── research/                            # search.py, fetch.py, verify.py, pipeline.py
│   ├── publishing/                          # gates.py（含客观题硬门禁）, option_shuffle.py, markdown_render.py, renderer.py, linkcheck.py, atomic.py
│   └── utils/                               # ids.py, time.py, text.py, logging.py（接 PrivacyGuard）, subprocess_utils.py
├── templates/                               # base, 首页, 文章列表, 学科总览, 学科详情, 文章详情, 知识索引, macros
├── static/
│   ├── favicon.svg                         # 单色太阳-水平线小图标
│   ├── css/style.css                        # 从零设计的纸墨/朱砂观测台年鉴样式，含移动端与暗色 token
│   ├── js/site.js                           # 列表筛选、选项随机/Fisher-Yates、信心状态、本地门控判卷、两刻度、导出/复制
│   └── vendor/katex/                        # 本地 vendor 的 KaTeX CSS/JS/字体 + MIT LICENSE（Phase 5 放入）
├── cloudflare/                              # Worker：Cron/dispatch、Owner OAuth、提交队列与社区反馈回调
├── tests/
├── scripts/                                 # prepare_public_root.py, publish_horizons.py, sync_private_state.py, derive_learner_context.py 等
├── pyproject.toml, requirements.txt, .python-version, .env.example, .gitignore, LICENSE, README.md
```

**私有状态仓库目录结构**（独立 Git 仓库，根目录记为 `<private_state_dir>`）：

```text
<private_state_dir>/
├── profile/
│   └── learner_context.json                 # 从真实个人背景挑选的私有学习上下文（字段白名单规范化；只供模型读）
├── feedback/
│   ├── domain_profiles.json                 # DomainProfileStore（系统推断画像）
│   └── records/<feedback_id>.json           # FeedbackRecord（原始作答记录，可选 difficulty_ratings）
├── runtime/
│   ├── run_state.json                       # RunStatePointer（单文件原子写）
│   └── runs/<run_id>/
│       ├── state.json                       # RunState（含 BudgetLedger、阶段状态）
│       ├── events.jsonl                     # 私有详细事件日志（完整保存于私有仓，但仍默认脱敏 API Key）
│       ├── artifacts/<stage>.json           # 各阶段产物（草稿、Dossier、ReviewReport 等）
│       ├── contexts/<stage>.json            # 可选：完整 Context 快照（默认在私有仓开启，仅本地/私有保存）
│       └── dry_run_preview/                 # Dry Run 渲染的预览站点与模拟状态（绝不发布到公开仓）
└── README.md                                # 说明本仓为私有状态仓，含 LICENSE 或私有声明
```

---

## 5. 数据流与 Context Assembly

### 5.1 五区持久化与双仓归属

| 分区 | 逻辑内容 | 物理归属（公开 / 私有） | 写入者 |
|---|---|---|---|
| Article Record | 标题、摘要、日期、标签、关键词、概念/理论 ID、来源、正文、客观题与解析、教学六维参数快照 | **公开仓** `data/articles/` | 原子发布器（公开侧 5 目录交换） |
| Knowledge Update | 概念/理论/关键词注册表、深化记录、关系边、Delta 归档 | **公开仓** `data/knowledge/` | 代码执行 LLM 的 `KnowledgeDelta` |
| Exploration Update | 学科覆盖统计、探索模式占比、候选池、排除记录（主题与判重原因，不含用户画像） | **公开仓** `data/exploration/` | 代码计算 |
| Embedding 索引 | 4 类向量缓存 | **公开仓** `data/embeddings/` | 代码（Embedding Provider 计算） |
| 用户理解画像与作答 | `DomainProfile`（推断）、`FeedbackRecord`（用户客观作答） | **私有仓** `feedback/` | `feedback/` 固定代码 |
| 运行状态与 Context | `RunState`、预算台账、阶段产物、Context 快照、详细运行日志 | **私有仓** `runtime/` | `core/` 代码 |

**公开 Article 的隐私净化规则**：`Article.teaching_spec` 只持久化六维数值、通用先修桥接与非个人化教学标签；`misconceptions_to_preempt` 来源已改为通用误区库/干扰项 `note`（非用户自由输入文字），且任何来自私有反馈的用户自定义文本（若未来开放补充评论）**绝不写入公开 Article、公开 Delta 或公开事件字段**。公开 JSON 发布门禁会检查不含私有目录标识符与已知敏感串模式。

### 5.2 Context Assembly（最小工作集 + 字符预算）

| 阶段 | Context 只含这些 | 明确不包含 | 默认上限（可配） |
|---|---|---|---|
| Explorer | 受控学科树与目标占比、长/短期欠覆盖排名、探索模式配额、近期 20 篇（标题+摘要+标签）、知识锚点摘要 | DomainProfile、反馈、历史正文 | ≤ 8k tokens 估算 |
| 价值评估 / 判重 | 候选列表；判重时附每候选召回的 Top-K 历史摘要与概念名 | 画像、历史全文 | 候选 ≤ 15/批；召回 ≤ 5 条/候选 |
| ZPD Assessor | 当前候选、`profile_summary`（相关学科 μ、C、三维细分、`guessing_ratio`（近期拿不准比例）、`unreadable_ratio`（近期看不懂题干比例）、通用 `misconceptions`）、`learner_context`（人工挑选并规范化的学习背景、目标、资源/时间约束、偏好、自我评估及难度校准提示）、召回概念锚点与 2 跳内先修子图、已接触概念集合 | 用户具体选了哪个选项、原始 FeedbackRecord 列表、被清理掉的敏感/断联信息、无关学科画像 | 锚点 ≤ 15；子图节点 ≤ 30 |
| Planner（LearningPlan） | 选定候选、去重结论、探索权重分、ZPD 与 TeachingSpec | 选题打分之外的候选细节 | 单候选小工作集 |
| Researcher | Topic + LearningPlan + 来源规范；第③步附代码截断后的核验材料包（每源 ≤ 8000 字符，总 ≤ 60k 字符） | DomainProfile、历史正文 | 查询 ≤ 8；抓取 ≤ 15；材料 ≤ 12 源 |
| Writer | 选题元数据、LearningPlan、TeachingSpec（六维与先修桥接）、`question_plan`（题号/题型/目标维度）、`learner_context`（精选背景、偏好与两轴难度提示）、ResearchDossier 与 `source_id` 白名单、客观题设计规范；（修订轮附）当前草稿与最新 ReviewReport | DomainProfile 原始数值与误区列表以外的个人数据（ZPD 已转成通用教学指令）、未采纳的个人背景、其他候选 | 篇幅预算内 |
| Reviewer | 当前草稿全文（含客观题选项/正误/解析）、ResearchDossier、TeachingSpec 与 `question_plan`、审核规范 | 多轮前历史草稿流水账 | 单篇草稿 |
| Knowledge Updater | 定稿正文与摘要、代码预匹配的已有 Concept Top-M、Keyword 近义候选对、已有 Theory 摘要 | DomainProfile、用户作答 | 已有概念 ≤ 40；近义关键词对 ≤ 30 |
| 错题讲解呈现（纯代码 `feedback/explain.py`，非 Agent） | 单题题干、全部选项 `note`/`misconception`、正确选项、整题 `explanation`、用户所选与信心状态 | 其他文章与历史画像 | 无 LLM 调用，零 Token 消耗 |

所有 Context 仅保存在**私有仓** `runtime/runs/<run_id>/contexts/`（若 `settings.runtime.save_full_contexts` 为 true；默认 `true` 存私有仓，测试用临时私有目录），不写公开仓。LLM 调用均为独立无状态单轮 `messages`（修订轮组装“原始结构化输入 + 当前草稿 + 最新 ReviewReport”，不累积无限聊天数组）。

---

## 6. Agent 阶段及接口（输入 / 输出 / 预算 / 退出条件）

所有 LLM Agent 继承 `agents/base.py` 的 `AgentStage`，统一由包装器执行 BudgetGuard 预检 → `LLMProvider.complete_structured()` → Schema 校验 → 真实 usage 记账 → 异常分类处理。以下是 v1.1 更新后的接口（客观判分不在此表，属于 `feedback/grading.py` 固定代码）：

| Agent 角色 | 方法 | 输入 Context | 输出 Schema | 阶段 max_calls（默认） | 退出条件与代码收尾 |
|---|---|---|---|---|---|
| Explorer（探索线索） | `propose_exploration_hints` | `ExplorerContext` | `ExplorationHints`（方向建议映射到合法学科 ID、各模式线索、避开方向） | 1（硬顶 2） | 未知学科 ID 代码丢弃并记警告 |
| Explorer（候选生成） | `generate_candidates` | `ExplorerContext` + 线索 + N=10 | `CandidateBatch`（title, description, 学科/小类/关键词、模式、`slug_hint`） | 1（硬顶 3，合法候选 < 60% N 时最多补 2 次） | 代码校验标签合法性与关键词归一；合法数 < 3 则失败 |
| Planner-价值评估 | `assess_candidates` | 合法候选列表 | 每候选 `knowledge_value` / `interdisciplinary_value` / `novelty_value`（0~1）与理由 | 1（硬顶 2） | 越界或漏候选触发 ≤1 次格式修正，否则按规则失败或裁剪（默认拒越界走重试） |
| Planner-判重 | `judge_duplicates` | 候选 + 代码召回 Top-K | 每候选 5 类 `category` + 重合文章 ID + 理由 + `angle` | 1（硬顶 2） | `fully_covered` → exclude；`allow_new_case_only=True` 时仅保留 `new_case`；重合文章 ID 必须 ∈ 召回集否则剔除 |
| ZPD Assessor | `assess` | `ZPDContext`（含 `guessing_ratio` / `unreadable_ratio`） | `ZPDReport`（先修掌握/待补、直觉锚点、支架建议、`in_zpd`、`teaching_dimensions` 六维 1~5） | 对 `zpd_top_k`（默认 3）候选各 1 次，硬顶 3 | 代码校验六维 1~5；低置信度或高 `unreadable_ratio` 时下调术语/引入速度冒进上限 |
| Planner-教学规划 | `build_learning_plan` | 选定候选、去重结论、探索分、ZPD、TeachingSpec | `LearningPlan`（3~5 个 `learning_objectives`、核心问题、`core_thesis`、`research_focus`） | 1（replan 时至多共 2 次，硬顶 2） | 代码忽略其任何改标签/改权重输出 |
| Researcher ① | `plan_research` | Topic + LearningPlan | `ResearchPlan`（查询词、优先权威域名、基础/证据问题、种子 URL 建议 ≤5） | 1（硬顶 2） | 代码截断查询至单轮 `max_search_queries=8`，SSRF 清洗域名与种子 URL |
| Researcher ③ | `synthesize` | 研究计划 + 核验材料包 | `ResearchDossier`（机制/因果/事实/数据/争议/边界/误区/类比 + 分基础与证据的 `source_ids`） | 1（硬顶 2 含分批合并） | 所有 `source_id` 必须 ∈ 代码白名单；无来源 `data_points` 代码丢弃；核验来源不足触发顺位 replan（≤1 次）或失败 |
| Writer | `write` / `revise` | `WriterContext`（含代码生成的 `question_plan`） | `DraftArticle`（title, summary, body_markdown, `core_concept_names`, `questions: list[DraftQuestion]`，及可选 `revised_learning_plan` / `revised_teaching_spec` 修正案） | 初稿 1 + 修订 ≤ 8 ⇒ 硬顶 9（预算另留修复/回退余量，阶段硬顶 14）；学习计划若尚未校准，进入首个必要修订前调用一次紧凑 PlanAmendment（工作写手模型、计 learning_plan 预算） | `DraftQuestion` 的 `question_type`、`dimension` 必须与 `question_plan` 对应项完全一致（代码硬校验）；非空修正案先由代码写回 `selection_plan.json`，Reviewer 与硬门禁以新计划/规格审核；客观题结构门禁通过后送 Reviewer |
| Reviewer | `review` | 草稿全文 + Dossier + 修订后的 LearningPlan/TeachingSpec + `question_plan` | `ReviewReport`（verdict + 12 项检查 + issues + `questions_alignment` 对每道 `question_id` 对齐度评价） | 最多 9 轮（预算另留修复/回退余量，阶段硬顶 14） | 代码交叉检查：任一 critical 或文献综述化 `strong` → 强制 verdict ≠ pass；只有最终 pass 才定稿 |
| Knowledge Updater | `summarize` | 定稿正文、已有 Concept Top-M、Keyword 近义对、Theory 摘要 | `KnowledgeDelta`（新概念、映射、深化、理论、关系、`keyword_merges`、探索延伸线索、`covered_topic_statement`） | 1（硬顶 2） | 代码执行合并、ID 映射、先修无环检查后 Apply 到 staging |

> 注（v1.2）：原 `Mistake Explainer` Agent 已移除。Writer 在 `DraftArticle` 中通过每个 `DraftOption` 的 `note`/`misconception` 与 `DraftQuestion.explanation` 一次性产出全部讲解文本；反馈后由 `feedback/explain.py` 的 `build_pre_generated_review` 纯代码组装 `QuestionReviewBundle`（`explanation_source="pre_generated_at_question_time"`），只读不改画像。

### 6.1 客观题题目契约（`DraftQuestion` → 定稿 `Question`）

- `DraftQuestion`（LLM 输出）：
  - `question_id`：`"q1"` ~ `"q8"`（由 `question_plan` 指定）
  - `question_type`：`"single_choice"` | `"multiple_choice"`（必须等于 `question_plan`）
  - `dimension`：`"concept"` | `"mechanism"` | `"transfer"`（必须等于 `question_plan`）
  - `question`：题干（5~300 字；要求清晰直白，避免双重否定与超纲术语堆砌——与 `unknown_unreadable` 信号联动）
  - `options`：选项列表，每项 `{option_id, text, note}`：
    - `option_id`：题内唯一短标识（如 `"o1"` ~ `"o5"`，代码强制按输入顺序重编为 `"o1".."ok"`，防 LLM 乱写 ID）；
    - `text`：选项文本（2~200 字，互不重复）；
    - `note`：该选项为什么正确或为什么错误的解析；对干扰项，`note` 即对应的通用误区说明（同时以代码生成的 `misconception_tag` 字段记录该干扰项误区短语，LLM 在 `DraftQuestion` 中为每个干扰项额外给 `misconception` 字符串，正确项该字段为 null）。
  - `correct_option_ids`：正确选项 `option_id` 列表。
  - `explanation`：整题原理总结解析（20~500 字，说明这题对应文章哪个核心原理）。
  - `objective_index`：对应 `learning_objectives` 下标（整数）。
- 代码转换为定稿 `Question`（写入 `Article.questions`）：
  - 将 `option_id` 规范化为 `"o1".."ok"`，同步修正 `correct_option_ids`。
  - 单选硬校验：`len(options) == 4`，`len(correct_option_ids) == 1`。
  - 多选硬校验：`4 <= len(options) <= 5`，`2 <= len(correct_option_ids) <= len(options) - 1`（**至少 2 个正确项、至少 1 个干扰项，杜绝“全选即对”**）。
  - 所有选项 `text` 经过去空白规范化后两两不同；每个干扰项必须有非空 `misconception` 说明。
  - 代码选项乱序：`random.Random(int.from_bytes(sha256(f"{article_id}:{question_id}".encode()).digest()[:8], "big")).shuffle(options)`（只打乱 `options` 数组顺序；`option_id` 不变，所以 `correct_option_ids` 无需任何修改！前端按数组位置渲染 A/B/C/D，判分按 `option_id` 集合比对，彻底消除位置错乱风险）。

---

## 7. 学科分类与选题算法（v2：14 个一级门类 + 独立兜底缓冲区）

选题公式、权重与物理隔离沿用 v1.0 已确认方案；分类词表于 2026-12-24 按用户要求升级为 v2，修正原 12 门类/77 小类的严重偏科，要点如下（完整公式与参数见原文档对应公式，实现时以本节与 `selection/scoring.py` 为准）：

- **门类与二级标签**：`config/disciplines.yaml` 定义 14 个受控一级门类。前 13 个正式门类共有 113 个固定、粗粒度、可复用的二级基础标签（含工程门类的 `artificial_intelligence_llm`「人工智能与大语言模型」，父子归属强校验），`target_share` 均未显式指定而均分 100%（各 1/13）；第 14 个 `buffer_emerging`「缓冲区与新兴」`subdisciplines: []`、`accepts_unlisted_tags: true` 且显式 `target_share: 0.0`（不分配强制配重）。`discipline_undercoverage` 对 `target_share <= 0` 返回 0，避免零配重门类因“欠覆盖”获得加分；Explorer 上下文中缓冲区 `is_cold=false`，缓冲候选的 `frontier` 模式降级为 `adjacent`。`Keywords` 仍自由生成 + 规范化/别名表/近义确认合并。
- **缓冲区规则（2026-12-26 收紧）**：缓冲区仅当主题与前 13 个一级门类及其全部二级标签都完全不沾边、无法归类时启用，且必须**单独使用**（`discipline_ids == ["buffer_emerging"]`，不得与正式门类混用或当作交叉学科）；模型不得向正式门类发明二级标签，也不得在缓冲区条目里混用其他门类的固定二级标签。缓冲区**不要求创建新标签**：`subdiscipline_ids` 可直接为空 `[]`；确需标记时才可选填 1 个新 `snake_case` 标签（`^[a-z][a-z0-9_]{1,79}$`），落盘后标为待人工审核归类。新标签不做自动晋级，后续由维护者审核并归入词表。
- **选题上下文与 UI**：Explorer 的 `discipline_coverage` 每项新增 `accepts_unlisted_tags`（`context.py`），Prompt 明确固定词表与开放池边界；学科总览/详情、文章标签和覆盖条均由 `config/disciplines.yaml` 与已发布数据动态生成，不硬编码 12/77 或具体学科名。缓冲区详情页列出待审新标签及其等效篇数，正式门类页仍只展示固定标签。
- **探索模式与标签**。Explorer 依据选题目的判断模式，另按核心机制标注 1~4 个一级门类。`deepening`、`adjacent`、`frontier` 均允许多标签，`frontier` 的冷门条件只看主学科。单一机制只涉及一个门类时可只标一个。
- **成文复核**。Knowledge Updater 在原有调用内对照正文与固定词表提出 `additional_subdiscipline_ids`。代码只追加合法且未重复的二级标签，并补齐父门类。超过 4 个门类或 8 个二级标签的建议跳过，缓冲区保持独立。候选、原主学科和探索模式不变。归档仅记录采纳的增补。文章、索引、学科覆盖和后续反馈使用成文标签与权重。历史文章改签后，已提交反馈需按原接收顺序从变更前的基线重放，避免旧画像和新归属重复累加。
- **分数分摊**：多标签文章对 `discipline_ids`（1~4 个）分配权重 `w_{i,d}`（默认等权 `1/k`，总和 = 1），等效文章数 $C(d)=\sum_i w_{i,d}$ 满足 $\sum_d C(d)=N$ 守恒；同时统计长期与近期窗口（默认最近 30 篇，`recent_window` 可配）占比。
- **四种探索模式**：`deepening`（深化）、`adjacent`（相邻拓展）、`interdisciplinary`（跨学科，代码强制 `len(discipline_ids) >= 2`）、`frontier`（陌生领域，`P_long(d) < cold_threshold(=0.03)`）。模式目标配额 `mode_targets`（默认各 0.25，和为 1）→ 模式赤字 $D_{\text{mode}}(m)=\text{clip}(0.5 + 2(T_m - P_{\text{mode}}(m)), 0, 1)$（冷启动用 $T_m$）。
- **确定性新颖度**：$N_{\text{det}} = \text{clip}(1 - (0.5 S_{\text{sem}} + 0.2 J_{\text{kw}} + 0.3 S_{\text{dom}}), 0, 1)$。语义相似度只做召回和打分特征，不直接删候选。
- **综合选题分（$S(c) \in [0,1]$）**：
  $$S(c) = w_{\text{long}}\tilde{U}_{\text{long}} + w_{\text{recent}}\tilde{U}_{\text{recent}} + w_{\text{know}}V_{\text{know}} + w_{\text{inter}}V_{\text{inter}} + w_{\text{nov}}(0.6 N_{\text{llm}} + 0.4 N_{\text{det}}) + w_{\text{mode}}B_{\text{mode}}$$
  默认权重：`w_long=0.16, w_recent=0.20, w_know=0.20, w_inter=0.10, w_nov=0.20, w_mode=0.14`（总和 1，加载校验）。
  其中 $\tilde{U}$ 为相对目标占比 $T_d$ 的欠覆盖分映射到 [0,1]（0 覆盖得正收益，超配 50% 得负惩罚，候选层面 `0.7*学科均值 + 0.3*主学科`）。
- **物理隔离**：`selection/` 不读取 `DomainProfile`、反馈记录、ZPD 难度分；配置测试用 AST 检查 + 极端画像对比回归测试保证。

---

## 8. Embedding 检索方案（v1.2：FAISS + SQLite，已实现于 `retrieval/`）

- **四个独立命名空间**（每命名空间对应一个 FAISS 文件 `<namespace>.faiss`）：
  - `article_title`（`entity_type="article"`，`entity_id=article_id`）
  - `article_summary`（`entity_type="article"`，`entity_id=article_id`）
  - `concept_description`（`entity_type="concept"`，`entity_id=concept_id`）
  - `topic_description`（`entity_type="topic"`，`entity_id=topic_id` 或候选 ID，关联 `article_id`）
- **双组件职责分工**：
  - **SQLite `data/embeddings/embeddings.sqlite`（持久事实源）**：表 `meta(key, value)` 存 `provider/model/dim/revision/distance="cosine"/format_version="2"`；表 `vectors(namespace, entity_id, entity_type, article_id, text_hash, faiss_id, dim, vector_blob, updated_at)`，主键 `(namespace, entity_id)`、唯一约束 `(namespace, faiss_id)`，`vector_blob` 存 **L2 归一化 float32** 原始字节（不做 6 位小数截断）。开启 WAL、`synchronous=FULL`，写事务用 `BEGIN IMMEDIATE` + 目录文件锁 `.embeddings.lock`（锁文件加入 `.gitignore`）。
  - **FAISS `<namespace>.faiss`**：类型统一为 `faiss.IndexIDMap2(faiss.IndexFlatIP(dim))`，支持任意非负 int64 `faiss_id` 与删除后留下的空洞；`search()` 用内积（IP）直接等价于余弦相似度。`upsert` 对同一 `(namespace, entity_id)` 复用原 `faiss_id` 更新，新条目单调递增分配 `faiss_id`。
- **一致性与自愈**：`manifest.json` 记录 `provider / model / dim / normalize=true / distance="cosine" / backend="faiss_sqlite" / format_version=2 / revision / namespaces{count,entity_type,faiss_file}`，与 SQLite `meta.revision` 对齐。打开索引或执行查询前校验：若发现 `.faiss` 文件损坏、缺失、向量条数（`ntotal`）与 SQLite 不符、或 `manifest.revision` 与 SQLite `revision` 不一致（例如崩溃发生在 SQLite 提交后、manifest 写入前），**自动从 SQLite 事务内重建对应 `.faiss`（临时文件 + `os.replace`）并回写 `manifest.json`**，无需重调 Embedding API。
- **模型/维度指纹隔离**：`provider`、`model` 或 `dim` 与已存索引不一致时抛 `EmbeddingIndexMismatchError`，**绝不混算不同模型的向量空间**，需全量重建索引目录。`RetrievalService` 也会校验传入 embedder 的模型与维度。
- **增量缓存**：规范化文本的 SHA256 `text_hash` 未变化的实体跳过 `embedder.embed()` 调用，只有新增或文本变动的实体才调用 Embedding 接口；支持 `prune_except` 清理已下线文章向量。所有返回 Top-K 按 `(-score, entity_id)` 确定性排序（同分平局按 ID 字典序，跨进程可复现）。
- **召回与判重解耦**：四库分别召回 Top-K（默认 `5 / 5 / 8 / 5`，可配）→ 代码聚合为 `RecallPacket` → LLM 判 5 类（`fully_covered`, `deepen`, `new_case`, `related_new`, `brand_new`）→ 代码 `apply_dedup_decisions` 映射 `status`：`fully_covered` → `excluded`；默认（`allow_new_case_only=false`）其余 4 类保留 `eligible`，`new_case` 附带角度约束。LLM 给出的 `overlapping_article_ids` 若不在代码召回集内（幻觉 ID）会被代码剔除。**绝不凭 Embedding 阈值直接删除候选。**
  - `allow_new_case_only` 语义说明：当前代码实现为 `True` 时**仅保留 `new_case` 类候选**（`deepen`/`related_new`/`brand_new`/`fully_covered` 均排除），默认 `False` 时仅排除 `fully_covered`。
- **ZPD 锚点召回**：用候选 Topic 描述查 `concept_description`（默认 Top-12，可配）与 `article_summary`（默认 Top-6，可配），供 `knowledge/graph.py` 拉取先修闭包与关系子图交 ZPD Assessor；Embedding 相似度不作难度分。
- **Mock 测试**：`HashingMockEmbedding` 生成确定性字符哈希向量，全程离线复现向量检索、缓存与自愈逻辑，测试零真实 API 调用。

---

## 9. ZPD 评估与难度系统（结合新反馈信号的微调）

- **六维 `TeachingSpec`**（整数 1~5）沿用：`concept_intro_rate`（概念引入速度）、`prereq_explanation_depth`（先修解释程度，1=解释最充分）、`derivation_depth`（推导深度）、`formalism_level`（数学与术语形式化程度）、`case_complexity`（案例复杂度）、`interdisciplinary_extension_depth`（跨学科延伸深度）；外加 `prerequisites_to_bridge`、`intuition_anchors`、`misconceptions_to_preempt`（通用误区说明）、`max_new_concepts`、`profile_confidence_band`。
- **v1.1 画像新信号如何影响 TeachingSpec（全部由代码计算比率，供 ZPD 参考并做硬约束）**：
  1. **`unreadable_ratio`（看不懂题干比例）**：最近窗口（默认该学科最近 20 次有信号反馈）中 `unknown_unreadable` 占比。若 ≥ 0.3 且样本数 ≥ 5，代码在 `TeachingSpec` 中附加硬性教学约束 `plain_language_emphasis: true`（要求 Writer 进一步白话解释专业术语、减少嵌套长句定义，出题题干也更直白；Reviewer 检查术语解释是否充分）。这调整的是**表达与概念引入教学**，**不降低掌握度 μ**。
  2. **`guessing_ratio`（拿不准比例）**：近期作答中 `guessing` 占比。若偏高（≥ 0.4 且样本 ≥ 5），代码向 ZPD/Writer 传递“该领域直觉锚点尚不稳固”信号，倾向在 `intuition_anchors` 和 `case_complexity` 上优先选贴近日常直觉的支架案例帮助建立扎实直觉（而非堆抽象公式）。同样不改变 `μ` 的数值、不参与选题。
  3. **`profile_confidence_band` 冷启动保护**：`C < 0.2` 为 `low`（含冷启动），强制 `formalism_level` 与 `concept_intro_rate` 软上限 ≤ 3。难度无永久初/中/高级标签，随每次运行的画像动态生成。

### 9.1 私有学习上下文与两轴难度校准（Phase 7 第二补丁）

- 私有仓 `profile/learner_profile.json` 可保留人工整理的真实个人背景原件（只作 provenance，不是 prompt）；`profile/learner_context.json` 是引擎唯一读取的、小得多的规范化视图，由 `normalize_learner_source()` / `scripts/derive_learner_context.py` 派生。原件及派生文件都只留在私有仓；公开站、公开数据、日志与话题选择/探索评分代码绝不读取它。
- `LearnerContext`（`schema_version=1`，`profile_kind="normalized_learner_context"`、`is_system_inference=false`）的字段：`updated_at`、`source_profile`（私有仓相对路径）、`source_sha256`、`output_language`（BCP-47 形式）、`learning_preferences`（最多 12 条 `{id, guidance, confidence}`；只有受控 id 映射为运行时短指令，不携带原件长文/证据）、`prior_knowledge`（最多 12 条 `{id, summary, use, confidence, disciplines, subdisciplines}`，来自人工声明的 `prior_knowledge_hypotheses`）、`interest_anchors`（最多 12 条 `{domain, confidence="well_attested", disciplines}`）、`difficulty_calibration`（`overall` 与 `by_discipline.<id>` 的 `CalibrationBucket`，每个桶含可选 `knowledge`/`language` 的 `DifficultyAxis{mean:1..5, sample_count>=1}`、`sample_count`、`last_rated_at`）。
- 原始个人档案不进入提示词：`learner_prompt_context()` 只投影 `output_language`、脱敏的 `learning_guidance` 短指令、与当前候选学科/子学科相交且置信度不为 low 的 `relevant_prior_knowledge`、与相关学科相交的 `optional_interest_anchors`，以及聚合后的两轴难度校准（`scope`、两轴均值、samples、1~5 自评含义）。探索/选题/判重的 Context 不调用它；ZPD/Writer 通过确定性规则将知识点/语言难度转为教学强度提示。`domain_profiles.json` 仍是系统由客观作答推导的统计，“我自报的背景与难度感受”与“系统推断的掌握概率”分开持久化。
- 每次反馈携带完整 `difficulty_ratings` 时，`update_difficulty_calibration()` 更新 `difficulty_calibration`：总体 `step=0.35`，首次样本设原值；各学科仅对文章所属类别按覆盖权重分账，`step=0.35*clamp(weight,0.25,1.0)`（多学科更温和，不重复计总样本）。公式 `new = old + step*(value-old)`，裁剪到 1..5 并保留 4 位小数；每个桶的样本数、`last_rated_at` 同步更新。缺失的自我评估（None）不更新；没有校准样本时 `difficulty_hints_for()` 返回 `scope="none"`，不做硬性难度约束；有相关学科样本时用按样本数加权的多学科均值，否则回退 overall。难度校准不改变 DomainProfile μ 或 Beta 权重，也不影响选题。

---


## 10. 用户反馈系统（客观题 + 把握度标注，防蒙对幻觉）

### 10.1 出题数量、题型与能力维度

- **题量**：不再固定 3 题。配置 `assessment.questions.min_count = 4`、`max_count = 8`、`target_count = 6`（默认目标 6 题，代码在生成 `question_plan` 时固定题数，默认就是 6 题，除非配置修改；文章发布硬门禁要求 `min_count <= len(questions) <= max_count`）。
- **题型随机分配（代码控制）**：`knowledge/question_plan.py` 使用种子化 RNG（`random.Random(seed)`，种子默认取 `run_id`，可通过 `--seed` 指定便于复现测试）：
  1. 先为 `concept`（概念理解）、`mechanism`（原理解释）、`transfer`（知识迁移）各分配至少 1 题（保证三维全覆盖）；剩余题位按配置维度权重（默认 `0.35 / 0.35 / 0.30`）抽取，共生成 `target_count` 个计划项。
  2. 为每个计划项按 `multiple_choice_probability`（默认 `0.35`）独立随机指定 `question_type` 为 `multiple_choice` 或 `single_choice`。默认混合概率（`0 < p < 1`）且题量 ≥ 4 时，若整批恰好全为同一种题型，代码会再用同一 RNG 随机翻转一个计划项，**保证每篇文章真实同时包含单选与多选**；显式配置 `p=0.0` / `p=1.0` 则分别保留全单选 / 全多选，便于消融与测试。每个计划项包含 `question_id`（`q1`..`qN`）、`question_type`、`dimension`。
- **用户答题成本**：点选选项 + 点一下把握状态即可提交，无需打字。

### 10.2 四态信心标记、双刻度与前端交互（原生 HTML/CSS/JS）

每题渲染一个独立的单选组 `confidence_state`（互斥，彻底避免“既完全不会又半会不会”的矛盾状态）：

| `confidence_state` 枚举值 | 页面中文标签 | 用户能否同时选答案选项 | 含义 |
|---|---|---|---|
| `sure`（默认选中） | 正常作答（有把握） | 是（也可留空表示不答） | 按自己理解作答；留空即跳过本题 |
| `guessing` | 半会不会 / 拿不准（大概推断） | 是（鼓励选出直觉倾向选项以便对照解析） | 答案是蒙的或推断的，拿不准 |
| `unknown_unreadable` | 完全不会：看不懂题干表述 | 选了此项，前端自动清空并禁用该题选项（代码端也强制忽略选项） | 题干或术语表述看不懂 |
| `unknown_unsolvable` | 完全不会：看懂了但不会做 | 同上，自动清空并禁用选项，代码强制忽略选项 | 理解题意但知识上不会做 |

- 前端交互细节：原生 JS 监听 `confidence_state` radio 变化，当选中非 `sure` 以外或需要清空的项时做友好禁用；即便用户禁用 JS，纯 HTML 表单仍可正常勾选，导出的 JSON 若出现 `unknown_*` 带选项的情况，**由后端代码强制忽略选项，不会因此报错拒绝用户**（健壮性设计）。
- 难度刻度：题目区开头渲染两项可选自评，分别为 `knowledge_difficulty`（本文章的选题知识点难度如何）与 `language_difficulty`（本文章的讲解语言难度如何），各为 1~5 的五档 radio（1 最浅 / 5 最难）。它们不是客观题、不参与本地得分，只在两项都选中时随 JSON 提交为 `difficulty_ratings`；只填一项时显示未完成提示，社区提交被阻止，导出也不写入不完整字段。后端用这两项作为后续选题之外的撰写难度校准信号。
- 选项呈现与门控：主视图只显示题干与 A/B/C/D（或 E）选项文本。正确答案与逐项解析初始位于 `hidden` 的 `.answer-analysis` 节点，没有可提前展开的 `<details>`；每次加载页面时浏览器用 Fisher-Yates 随机打乱选项展示顺序并同步重算字母、正确项标注和逐项解析顺序（稳定 `option_id` 不变）。点击“查看结果与解析（仅本页）”后，纯前端 JS 按稳定 ID 判卷，对所有题揭示正确选项、逐项理由和整题解析；未作答/完全不会标为不计分，`拿不准` 可对照本地判卷但不增加后端掌握度。修改选择或把握度会隐藏解析。判卷不需要身份认证、不调用接口、不上传也不写仓库；CLI 与社区登录提交另属独立流程。说明：刻意查看 HTML 源码仍能看到文本，真正的画像判分只以本地/CI 代码读取的提交 JSON 为准。

### 10.3 判分与画像更新权重矩阵（核心规则，全部固定代码）

设单题基础权重 `base_weight = w_base`（默认 `0.8`），多选默认全对得分制 `multi_select_partial_credit = false`。

对一道题，代码先根据用户提交计算 `selected_option_ids` 与 `is_correct`（`bool | null`）：

1. **有效作答集合与状态归一化（代码）**：
   - 若 `confidence_state ∈ {"unknown_unreadable", "unknown_unsolvable"}`：强制清空有效选项 `effective_selected = []`（用户即使误选了选项也不计入）。
   - 否则 `effective_selected = selected_option_ids`。
   - 计算 `is_correct`：仅当 `effective_selected` 非空时判分（单选：长度 1 且属于 `correct_option_ids`；多选：`set(effective_selected) == set(correct_option_ids)`），否则为 `None`（未选答案）。

2. **四类分支对 `(discipline_id, dimension)` 画像的影响**（`discipline_ids` 取本文学科标签，按分摊权重 $w_{d}$ 分配到各关联大类，保证跨学科总权重守恒不放大；单篇文章对单个 `(d, dim)` 的总有效权重 $w$ 累计封顶 `max_weight_per_article`，默认 **2.0**，单题权重上限 `max_weight_per_question` 默认 **0.8**）：

| `confidence_state` | 作答情况 | 是否改 `α/β`（掌握均值 μ） | 权重 $w$ | 是否涨置信度 `C`（`evidence_weight`） | 辅助信号记录（供 ZPD 用，不进 α/β） |
|---|---|---|---|---|---|
| `sure` | 未选选项（空答/跳过） | **不改** | 0 | **不涨** | 仅原始记录记 `skipped`，不推断没掌握 |
| `guessing` | 选了选项（无论蒙对或蒙错） | **不改（蒙对 μ 纹丝不动！）** | **0** | **不涨**（掌握证据计数 `evidence_count` 也不加） | `guessing_count += 1`（及近窗 `guessing_ratio` 上升，提示 ZPD 加强直觉支架） |
| `guessing` | 未选选项 | 不改 | 0 | 不涨 | 视同跳过（不重复累加 guessing 率分母之外负担，计入 `guessing_count` 可配——默认只在有选择时计，保持简单：**只要 confidence_state==guessing 就累加 guessing 计数，不动 μ**） |
| `unknown_unreadable` | 无需选项 | **不改（绝不因看不懂题干惩罚知识掌握）** | 对 μ 权重 **0** | **不涨**（掌握置信度 C 不变） | `unreadable_count += 1`（记录 `source_article_id` 与 `question_id`，近窗 `unreadable_ratio` 上升 → 触发后续表述直白化教学约束） |
| `unknown_unsolvable` | 无需选项 | **温和下调 μ**：`α += 0`，`β += w` | `w = w_base × unknown_unsolvable_weight_factor`（默认因子 `0.5`，即 `w = 0.4`） | **小幅上升**（这是真实“还不会”的证据） | 记录对应考察概念到 `knowledge_gaps`（带时间，供 ZPD 后续桥接参考） |
| `sure` | 有有效选择且判对 | `α += w` | `w = w_base`（`0.8`） | 上升 | `evidence_count += 1` |
| `sure` | 有有效选择且判错 | `β += w` | `w = w_base`（`0.8`） | 上升 | 把所选干扰项的通用 `misconception` 说明（非用户自由文本）记入该学科 `misconceptions`；`evidence_count += 1` |

> 对比效果（默认 α₀=β₀=2、`w_base=0.8`、`confidence_half_saturation=5.0`）：
> - **蒙对一道题并勾选 `guessing`**：$\mu$ 保持原值不变，$C$ 保持原值不变（完全防止“乱猜蒙对导致能力幻觉”）。
> - **勾 `unknown_unsolvable`（看懂不会做）**：单次 `w = 0.4`，若初始 $\mu=0.5$，更新后 $\mu = 2.0 / (4.0 + 0.4) = 0.455$（仅温和下降 0.045，不会因一次不会就判死刑），`C` 仅微升。
> - **勾 `unknown_unreadable`（看不懂题干）**：$\mu$ 与 $C$ 完全不变，但该学科 `unreadable_count` 增加，后续系统会在该领域把术语与题干讲得更直白。
> - **正常作答答对/答错（`sure`）**：`w = 0.8`，初始 $\mu$ 分别变为 `2.64/4.8 = 0.55` 或 `2.0/4.8 = 0.417`，$C \approx 0.138$。单次表现不会导致能力定论。

- **多选部分分说明**：默认严格全对得分（`q=1` 或 `0`），防止用户把所有选项勾上蒙对。若希望漏选给部分鼓励，可在 `settings.yaml` 设 `assessment.multi_select_partial_credit: true`（此时漏选且无错选给 `q=0.5`、多选错选给 `q=0`），但默认关闭最严谨。
- **幂等与无 LLM 评分**：`feedback_id = "fb_" + sha256(article_id + canonical_responses_json)[:16]`（同一用户对同一篇相同勾选重复导入直接返回“已处理，未重复更新”，幂等键不含时间戳，防止用户重复点导出刷画像！原 v1.0 把 `submitted_at` 放进 hash 会导致每次导出时间不同重复加分，v1.1 修正为**不含时间戳的内容哈希**——重要防刷修正！）。
- **无惩罚性机制**：依然不设强制考试、遗忘曲线、强制复习、连续打卡或定期测验；不答没有任何负面后果。

### 10.4 反馈记录与导出格式

- 前端导出的原始文件（`feedback-<article_id>.json`）：
  - `format_version: 1`
  - `article_id`
  - `exported_at`（客户端生成，仅参考）
  - `responses`: 每题一项 `{question_id, confidence_state, selected_option_ids}`（**不含也不信 `is_correct`**）
  - `difficulty_ratings`（可选）：`{knowledge_difficulty: 1..5, language_difficulty: 1..5}`，只有两项自评都选时才由前端导出；后端模型也要求出现时两项齐全。
- 入库 `FeedbackRecord`（存私有仓）字段：
  - `feedback_id`（不含时间戳的作答内容哈希；为兼容已存在的旧记录，不把可选刻度混入 ID）
  - `article_id`、`received_at`（代码当前 UTC 时间）
  - `source`：`"web_export" | "cli"`
  - `results`：每题代码计算后的完整判定结果 `{question_id, dimension, confidence_state, selected_option_ids（用户原始勾选）, effective_selected_option_ids, is_correct: bool|null, weight_applied: float, applied_to_profile: bool, skipped_reason: string|null}`
  - `difficulty_ratings`（可选）：用户完整自评；无自评的旧/新提交均为 null
  - `profile_updated`：bool（掌握度画像代码事务成功后置 true）
  - `learner_profile_updated`：bool（本次是否更新了私有 `profile/learner_context.json` 的难度校准）。

---

## 11. Researcher 资料检索与证据核验（沿用已确认方案）

- 固定 3 步流水线（1 次 LLM 研究计划 → 代码限量检索/抓取/核验 → 1 次 LLM 综合 Dossier），不用 ReAct 无限循环。
- 默认免 Key 源：OpenAlex（论文检索、OA 链接、摘要还原）+ Crossref（DOI 存在性与标题/作者/年份/期刊核验覆盖）+ 权威域名直抓/种子 URL（SEP、Scholarpedia、Britannica、MIT OCW、机构文档等）。可选开启 `tavily` / `brave`（读对应 API Key）。
- 来源分 `foundational`（基础框架）与 `evidence`（实验/数据证据）分开管理；`access_level` 区分 `fulltext` / `abstract_and_metadata` / `landing_page`，具体实验数字只能引用全文可读来源；反爬 403 但 DOI 验证通过的论文按摘要级证据使用。
- 网页提取用标准库 `html.parser` 去噪；URL 检查 HEAD→GET 回退（超时、字节上限、重定向上限）；正文引用 token `[^src_xxx]` 由代码替换为文末锚点链接，文末参考文献列表完全由模板根据结构化 `Source` 生成。

---

## 12. 可靠性、预算与状态管理（含跨仓对账恢复）

### 12.1 状态机与存放位置（全部在私有仓 `runtime/`）

- `RunStatus` / `StageStatus`：`pending` / `running` / `completed` / `failed` / `awaiting_approval` / `skipped`。
- 文件位置（全部在私有目录 `<private_state_dir>/runtime/`）：
  - `run_state.json`：最近运行指针（写 `.tmp` + `os.replace` 原子替换）。
  - `runs/<run_id>/state.json`：完整 `RunState`（阶段状态、`input_hash`、`replan_count`、`revision_count`、`BudgetLedger`、`git_status`、`private_git_status`）。
  - `runs/<run_id>/artifacts/<stage>.json`：各阶段通过 Schema 校验的输出（供独立恢复/重放）。
  - `runs/<run_id>/events.jsonl`：追加写详细事件日志（**即使存私有仓，也统一走 PrivacyGuard 脱敏 API Key/Token，且敏感用户内容只存于结构化 JSON 文件而不冗余刷进日志文本**）。
  - `runs/<run_id>/engine.log`：本次运行的追加写运行日志（权限 `0600`），同时镜像到 CLI/Actions stderr；只记录阶段、模型、传输方式、尝试/重试、首字延迟、耗时、分片数、token 用量等运维元数据，以及脱敏后的错误类型，不记录提示词或模型逐字正文。
  - `runs/<run_id>/llm_raw/<UTC时间>_<序号>_<阶段>_<模型>_<sse|json>.jsonl`：**每次实际 HTTP 尝试**一个独立文件（权限 `0600`），写入该次模型回传：流式时逐 chunk 即时追加原始 SSE JSON（含 `reasoning_content` / `refusal` / usage / finish_reason 等），普通响应保存完整 JSON；失败时保留到中断点为止的 partial 与错误元数据。它们包含模型输出的完整原文，只存私有状态仓的对应 run，绝不上传公开仓或写入 Actions 标准日志；诊断文件 I/O 失败只 warning，不拖垮模型请求。

### 12.2 独立执行、恢复与跨仓对账

- `--resume <run_id>`：从首个非 `completed` 阶段继续；上游阶段只有同时满足“状态 completed + 产物文件存在且过 Schema + `input_hash` 与当前上游一致”才复用，不重复调 LLM。
- `--from-stage <stage> --run-id <id>`：重跑指定阶段，代码自动将该阶段及所有下游阶段标记 `pending`（防止用旧草稿配新审核）。
- **跨仓对账（Reconciliation on Startup）**：由于文章与公开知识状态在公开仓原子提交，而 `RunState` 存私有仓，两者无法在同一目录 rename 事务内，采用**以公开仓事实为准的对账机制**：
  1. 任何运行启动时，代码读取公开 `articles/index.json` 中所有 `(article_id, publish_date, run_id)` 集合。
  2. 若发现私有 `RunState.status` 为 `running`（或非终态）且其 `run_id` 已出现在公开已发布 `Article` 记录中，且对应 `data/knowledge`、`data/exploration` 中也包含该文章关联记录 → 说明上次在“公开侧已提交、私有状态未更新”之间中断：代码自动将私有 `RunState` 补偿标记为 `completed`（备注 `reconciled_from_public_commit`），不重复执行文章生成与发布。
  3. 若私有 `RunState` 为 `completed` 但公开 `articles` 中没有该 `selected_article_id` → 视为状态异常不一致：代码拒绝盲目跳过，将该 Run 标记回 `failed` 并输出告警（只含 run_id 与 article_id）。
  4. “每日最多一次发布”判定**同时检查**公开 `articles/index.json` 的 `publish_date`（主依据，不可伪造）与当日 `completed` RunState。即使私有状态丢失或回滚，也绝不会在同一天重复发布文章。此特性支持 `--allow-multiple-today` 人工显式覆盖（默认关闭，CI 不开启）。

### 12.3 预算限制与有限重试（BudgetGuard）

运行时指标：`max_total_llm_calls = 140`、11 个细粒度调用键阶段 `max_calls` 硬顶（总和 135，详见 §22 与 §31）、`max_total_tokens = 4000000`（预检 `used + est_prompt + max_output_tokens <= max`）、`max_cost_usd = 2.0`（配置单价时生效）；这些上限包含瞬时 HTTP 重试、结构化格式修复、外层契约修复、重校准与一次基础模型回退的余量，不是典型调用量。Researcher 单轮检索 ≤8 / 单轮抓取 ≤15（运行级全程总预算分别为 `max_run_search_queries=24`、`max_run_pages_fetched=45`，重规划共享剩余额度）；修订 ≤ 24 轮；重规划 ≤ 1 次；HTTP/网络重试由 provider 独占执行：`llm.max_retries`（默认 2 次，环境变量 `LLM_MAX_RETRIES`，允许 0..5）控制超时/连接错误、408/409/425/429 与全部 5xx 的指数退避（1s 起、封顶 20s、±10% 抖动；`GIT_TERMINAL_PROMPT=0` 思想同样用于所有外部命令禁止交互挂起）；401/403/404 等其余 4xx 立即失败；HTTP 200 但 `message.refusal` 非空、`finish_reason=content_filter` 或短非 JSON 回复是自然语言拒绝时，立即抛 `ModelRefusalError`，既不重试也不做格式修复，直接进入 §22.2 的阶段回退；JSON Schema 解析失败格式修正重试 ≤ 1 次（计入调用与 Token 预算）。预算耗尽、审核超轮（默认 `abort`）均立即终止不重试（阶段专属模型失败时按 §22.2 自动回退到基础 `llm` 最终兜底，但 `BudgetExceededError` 绝不回退）。恢复运行继承已累计 Token 台账，不可通过重启刷预算。

### 12.4 Dry Run 模式（与私有仓零副作用兼容）

1. **默认 `--dry-run`（纯离线 Mock）**：使用 Mock LLM 与 Mock Embedding，跑通统计、选题、召回、Context、各阶段 Prompt 渲染检查、Mock 输出、知识更新内存模拟与 HTML 渲染，**所有产物只写入用户指定 `--out-dir`（未指定则写入系统临时目录 `tempfile.mkdtemp()`）**。运行前后对公开 `data/`、`site/` 及配置的私有状态目录计算递归文件哈希，测试断言**三者全部 100% 不变**。
2. **`--dry-run --live-llm`（显式双参数真实模型演练）**：真实调用 LLM/Embedding 与检索，但全部输出隔离写入指定临时目录/`--out-dir`，不替换正式公开数据，也不更新正式私有画像（DomainProfile 只读不写）。供 Phase 7 试运行验收审阅。

---

## 13. 双仓库同步、Token 安全与 Actions 日志脱敏（v1.1 核心新增节）

### 13.1 私有仓库接入方式

- **本地运行**：
  - 私有仓库 clone 到**公开仓库外部**的独立路径，例如 `/Users/page/Documents/GitHub/cognitive-evolution-engine-state`。
  - 通过环境变量 `CE_PRIVATE_STATE_DIR`（注册在 `config/env.py`）告诉系统私有状态根目录；未设置时本地命令报错并给出指引（防止误把画像写到默认公开目录），或者测试显式传入 `--private-state-dir <tmpdir>`。检查器强制校验：`private_state_dir` 解析后的真实路径（`Path.resolve()`）**绝不能位于公开仓库工作区 `repo_root` 之内**——从根上阻断隐私文件落进公开 Git 仓库（测试专用临时目录除外，同样隔离在系统 `/tmp` 下）。
- **远端私有仓访问凭证（Token）**：
  - 用户创建一个 **GitHub Fine-grained Personal Access Token**（推荐，不用经典全权限 `repo` token）：
    - `Resource owner`：用户本人（`Hisou-Tenshi`）；
    - `Repository access`：选 **Only select repositories** → 仅勾选私有仓库 `cognitive-evolution-engine-state`；
    - `Permissions` → `Repository permissions`：**`Contents: Read and write`**（读取与回写画像/运行状态必需），其余权限全部 `No access`（`Metadata: Read-only` 为 GitHub 自动附带必需项）；
    - 设置合理过期时间（如 90 天或自定义），到期前在私有仓库 `README`/运维文档提示轮换。
  - 将该 Token 存到**公开仓库的 GitHub Secrets**，名称 `PRIVATE_STATE_REPO_TOKEN`（清晰区别于默认 `GITHUB_TOKEN`）。私有仓库名属于非机密信息，存 GitHub Actions **Variables** `PRIVATE_STATE_REPO`（值如 `Hisou-Tenshi/cognitive-evolution-engine-state`）。
  - 若 Token 同时具备读取私有仓与推送私有仓权限，Actions 内只需这一个 Secret 即可完成检出与回写，权限严格限定在这一个私有仓库，即便泄露也不能操作你的其他公开/私有仓库。本地运行则使用用户本地已登录的 `gh` 凭据或本地 SSH/HTTPS 凭据助手（本机 `gh auth` 已具备 repo 权限，无需额外配置 PAT）。

### 13.2 GitHub Actions 中的检出与回写步骤（Phase 6 实现细节预览）

```text
1. actions/checkout（公开仓，persist-credentials: true）
2. actions/checkout（私有仓）：
     with:
       repository: ${{ vars.PRIVATE_STATE_REPO }}
       token: ${{ secrets.PRIVATE_STATE_REPO_TOKEN }}
       path: .private-state
       persist-credentials: true      # token 存于 .private-state/.git/config 的 http.extraheader，由 checkout 自动注入
3. 立即将该目录加入公开仓本地 git 排除（不修改公开仓任何已跟踪文件）：
     echo ".private-state/" >> .git/info/exclude
   同时运行代码自检命令 `python -m cognitive_engine validate --check-workspace-isolation`
     断言 .private-state 未被公开仓 git 跟踪、未出现在 git ls-files 中。
4. 配置 Python 环境（setup-python 3.13 + 安装依赖 + 先跑 pytest 单元测试，测试全离线 Mock 绝不触碰私有目录）
5. 设置环境变量运行主程序：
     CE_PRIVATE_STATE_DIR=${{ github.workspace }}/.private-state
     LLM_API_KEY=${{ secrets.LLM_API_KEY }}
     EMBEDDING_API_KEY=${{ secrets.EMBEDDING_API_KEY }}
     ... 执行 python -m cognitive_engine run [--dry-run] ...
6. 若正式运行成功（非 dry-run）：
   a) 私有仓回写：python -m cognitive_engine state sync --push-private
      （固定代码进入 .private-state 执行：git pull --rebase（带冲突保护与超时）→ git add feedback runtime（显式路径白名单！）→
        git diff --cached --quiet 判断无变更则跳过 → git commit -m "chore(state): sync run <run_id>"（message 不含画像/答案内容）
        → GIT_TERMINAL_PROMPT=0 git push（捕获输出脱敏，超时 60s，最多重试 2 次））
   b) 公开仓提交：固定代码只执行
      git add data/articles data/knowledge data/exploration data/embeddings site
      随后运行代码断言：`git status --porcelain` 输出的所有路径 100% 属于上述白名单前缀（绝不用 `git add .` 或 `git add -A`）；
      断言通过才 git commit 与 git push。
7. 收尾步骤（`if: always()`）：
   - 运行 `python -m cognitive_engine validate --audit-public-repo` 检查公开仓待提交/已提交文件不含 `domain_profiles`、`feedback/records`、私有仓路径引用等禁用模式（若发现立即报错并阻止公开 push）。
   - 清理工作区临时私有检出目录（runner VM 本身一次性销毁）。
```

### 13.3 Actions Log 不流出隐私的四层防护（PrivacyGuard）

仅靠 GitHub Actions 自动打码 Secrets 不够（用户作答内容、画像数值不是 GitHub Secrets，平台不会自动打码），因此设计四层确定性防线：

1. **第一层：结构化白名单日志 API（源头不生产隐私日志）**
   - 禁止业务代码直接调用 `logger.info(f"...{context}...")`、`print(prompt)` 或 `logger.debug(payload)`。
   - 所有运行日志统一通过 `run_logger.event(event_type, stage=..., status=..., public_ids=[...], metrics={...})` 发出。该函数对字段做**类型与白名单强制校验**：
     - `event_type` / `stage` / `status`：必须属于预定义常量枚举；
     - `public_ids`：每个值必须匹配公开 ID 正则（`article_id`、`discipline_id`、`subdiscipline_id`、`concept_id`、`source_id`、`run_id`、`candidate_id`、`question_id`）；
     - `metrics`：只允许 `int`、`float`、`bool`（或预定义英文枚举字符串如 `"pass"`、`"interdisciplinary"`），数值代表数量、耗时、token 数、分数，**不接收任意自然语言字符串**。
   - 未通过校验的字段一律替换为 `"[SUPPRESSED]"` 并记录一次内部审计计数。因此**用户选了什么选项、画像均值多少、LLM 返回了什么文字，根本没有通道进入标准运行日志**。标准日志只可能出现诸如：
     `{"ts":"...","stage":"zpd","event":"stage_completed","status":"completed","metrics":{"duration_ms":2410,"candidates_evaluated":3}}`。
2. **第二层：敏感串动态注册与实时替换（防异常堆栈/意外回显）**
   - `core/privacy.py` 维护进程内 `SensitiveDataRegistry`：启动时自动登记所有环境变量密钥（`LLM_API_KEY`、`EMBEDDING_API_KEY`、`PRIVATE_STATE_REPO_TOKEN`、`TAVILY_API_KEY`、`BRAVE_API_KEY`）以及私有仓配置里的敏感标记。
   - 当读取用户作答记录或构造 Context 时，对长度 ≥ 12 的用户原始作答选项相关文本不登记（我们选项是公开文章里的文字！真正需要防的是：用户的私有运行文件内容、Token、以及私有画像里的特殊备注——选项文字本身来自公开文章，不算隐私，但**用户选了哪几个选项**是隐私）。因此额外把运行时拼出的私有片段（如 FeedbackRecord JSON 序列化片段）加入临时敏感集合。
   - 所有 logging Handler 与顶层异常钩子挂载 `RedactionFilter`：用 Aho-Corasick 或高效多模式替换把文本中出现的任何已登记敏感串（≥ 8 字符）替换为 `[REDACTED]`；同时正则替换所有 `https://<非空白@>+@` 形式的 URL 凭证为 `https://[REDACTED]@`（防 git URL 带 token 泄露）、替换 `Authorization: Bearer xxx` 为 `Authorization: Bearer [REDACTED]`。
3. **第三层：子进程输出强制捕获与清洗（防 git 命令绕过 Python 日志）**
   - 代码中禁止 `subprocess.run(...)` 不带 `capture_output=True` 直接让子进程继承终端 stdout/stderr。
   - 统一通过 `utils/subprocess_utils.py` 执行所有外部命令（git 等）：设置 `capture_output=True, text=True, timeout=<配置超时>` 与 `env`（含 `GIT_TERMINAL_PROMPT=0`），拿到 `stdout`/`stderr` 后**先经 RedactionFilter 过滤 token/URL 凭证**，再只把退出码与脱敏后的简短摘要写入日志；stdout/stderr 原文（若含敏感路径内容）不原样转发。
   - HTTP 客户端异常处理同理：遇到非 2xx 响应，日志只记录 `status_code`、URL 的 `scheme://host/path`（**剥掉 query string**，防止 `?api_key=` 泄露）和响应头中的 `x-request-id`；**绝不把响应 body 原文打进日志**（某些 API 报错会回显请求片段）。调试所需的响应片段如确需留存，只写私有仓 `runtime/runs/<id>/debug/` 的截断文件。
4. **第四层：CI 汇总报告与测试蜜罐验证**
   - GitHub Actions Step Summary（`$GITHUB_STEP_SUMMARY`）也只写公开文章标题/ID、公开统计指标、token 用量与状态，不写画像变化细节或答题正确率明细。
   - 单元测试 `tests/test_privacy_logging.py` 使用“蜜罐隐私数据”（如把模拟用户私有备注 `MY_SECRET_NOTE_DO_NOT_LEAK`、伪造 token `ghp_FAKESECRETTOKEN1234567890` 放入私有仓文件、API 报错响应体、git stderr URL），触发正常流程、异常抛出、子进程失败、HTTP 400 四条路径，捕获全部 stdout/stderr/logging 输出，**断言任何一处均不包含蜜罐明文**。

**流式详细日志的边界（2026-12-25）**：`engine.log` 与 stderr 的模型调用日志仍只包含固定运维字段（stage/model/transport/attempt、首字和总耗时、chunks、usage、finish_reason、请求 ID）与截断后的异常类型/内部错误文案；经运行级 `PrivacyGuard`（含运行目录与配置密钥）使用 `RedactingFormatter` 脱敏。逐字响应正文只进入私有 `llm_raw/`，不进入 `engine.log`、stderr、Actions 上传日志或 `fallback_log.reason`；raw 文件不保存 prompt/Authorization。需要排查模型输出时，只从受控的本机/私有仓 run 目录读取这些 JSONL，不应把正文复制到公开 issue、Actions 日志或提交。

### 13.4 公开产物门禁的隐私检查

`publishing/gates.py` 增加 `privacy_leak_check`：
- 检查所有写入公开 `data/` 的 JSON 文本不包含 `private_state_dir` 的绝对路径字符串（如 `/Users/page/...`），不包含 `.private-state` 字样，不包含环境变量中的 Token 值。
- 公开文章中只含客观通用误区说明（出题选项自带的 `note`），不含任何用户私有标记。

---

## 14. 原子发布与失败恢复方案（公开侧 5 目录原子提交）

- **一致性不变量**：`data/articles/index.json` 与 `<article_id>.json`、知识库概念/理论引用、探索统计、`site/` 全部 HTML 与索引始终一致（四者全部在公开仓内，一次性交换）。私有侧 `RunState` 通过 §12.2 的跨仓对账保证最终一致。
- **Staging 隔离构建**：在公开仓库根 `.staging/<run_id>/`（与公开 `data/`、`site/` 同一文件系统；`.staging/` 写入公开 `.gitignore`）生成新版 `articles/`、`knowledge/`、`exploration/`、`embeddings/`、`site/` 五个完整目录。先计算好新向量（拿锁前完成 Embedding 网络调用），拿锁后只做本地文件生成与校验，缩短临界区。
- **发布前硬门禁（全过才提交）**：
  1. JSON Schema 全量校验（Pydantic + `jsonschema`）；
  2. 学科标签合法性与父子归属、`discipline_weights` 总和为 1；
  3. 交叉引用完整（`concept_ids`/`theory_ids` 在注册表存在、`Article`↔`Concept` 反向列表一致、正文 `[^src_]` 引用均在本文 `sources` 白名单）；
  4. 文章篇幅（默认 2200~12000 中文字符）与无模板占位残留；
  5. **客观题硬门禁**：题数 ∈ `[min_count, max_count]`（默认 4~8）；`concept`/`mechanism`/`transfer` 三个能力维度均至少有 1 题覆盖；单选 4 选项 1 正确，多选 4~5 选项 2~(N-1) 正确，选项文本不重复，`option_id` 唯一，`correct_option_ids` 均存在，干扰项均有 `note`；正文与选项通过引用来源验证；
  6. 来源门禁：所有 `Source` 满足 `verified_doi == true` 或 `url_reachable == true`，无 `verified == false` 来源；
  7. HTML 渲染成功与全站内部链接检查（`linkcheck.py` 零断链），首页含最新文章；
  8. §13.4 隐私泄露扫描通过。
- **两步目录 rename + Journal 回滚**（协议同 v1.0，技术正确性保证）：
  - 因为 POSIX 下 `os.replace` 不能覆盖非空目录，按固定顺序对 5 个目标目录执行：`os.rename(正式目录 → .backup/<run_id>/<name>)`（目标路径此时不存在，原子）→ `os.rename(.staging/<run_id>/<name> → 正式目录)`（原子）；每步前后写 `journal.jsonl`（`O_APPEND` + `flush` + `os.fsync`）并记录 `backup_start/done`、`install_start/done`。
  - 全程持有公开仓 `data/runtime` 之外的公开锁文件（例如公开仓库根 `.publish.lock` 或私有 runtime 锁文件——放 `<repo_root>/.publish.lock` 并用 `.gitignore` 忽略，防止公开 `data/` 里出现非交换集合的锁文件混乱）。
  - 异常时按 journal 逆序恢复：已安装的新目录移回 `.staging` 并把 `.backup` 旧目录 rename 回原位；只有备份已移走而新的未装上的，直接把备份移回原位。
  - 启动恢复 `recover_if_needed()`：发现 `manifest.json` 状态为 `committing` 的备份目录即按 journal 自动恢复至旧一致版本；为 `completed` 的则清理残留备份。
  - 提交成功后原子更新 manifest 为 `completed` 并清理 `.backup`/`.staging`。

---

## 15. 前端渲染与本地服务器验证（客观题交互 + 本地 KaTeX）

### 15.1 页面清单与展示字段

| 页面 | 路径 | 展示内容 |
|---|---|---|
| 首页 | `site/index.html` | 系统介绍（探索而非考试、反馈自愿且不记仇）；最新文章主卡片；最近 6 篇卡片；长/短期学科覆盖概览条 |
| 文章列表 | `site/articles/index.html` | 按时间倒序（年/月分组），原生 JS 关键词与学科筛选（无 JS 完整可读） |
| 学科总览 / 详情 | `site/disciplines/index.html`、`site/disciplines/<id>/index.html` | 分数分摊等效篇数与占比、二级基础标签（缓冲区额外列出待审新标签及其篇数）、跨学科文章同时关联展示并标注交叉标签 |
| 文章详情 | `site/articles/<article_id>/index.html` | 标题、日期、学科标签链接、摘要、正文（含公式与来源角标）、核心概念、分基础/证据两组的参考资料（含可点 URL 与 DOI 链接）、**客观检验题区**、上一篇/下一篇 |
| 历史知识索引 | `site/knowledge/index.html` | 核心概念列表（描述、首次/覆盖文章链接、相关概念、学科标签）与理论（Theory）列表、关键词索引 |

### 15.2 客观检验题区域设计（零后端依赖，纯原生交互）

每道题渲染一个 `<fieldset class="quiz-item" data-question-id="q1">`：
1. 题目标签行：`第 1 题 · 单选题 · 概念理解`（多选标 `多选题（全部选对得分）`）；默认混合概率下每篇至少各有一道单选与多选（见 §10.1）。
2. 题干文本。
3. 选项列表（主视图按浏览器每次加载的 Fisher-Yates 随机顺序重新标注 **A / B / C / D (/ E)**；稳定 `option_id` 不变）：
   - 单选用 `<input type="radio" name="answer-q1" value="<option_id>">`；多选用 `<input type="checkbox" name="answer-q1" value="<option_id>">`；选项附带 `data-correct` 供本地判分。
4. 把握状态选择组（`<div class="confidence-group" role="radiogroup" aria-label="本题把握程度">`）：4 个互斥 radio（默认勾选 `sure`）：
   - `sure`：正常作答（不答可留空选项）
   - `guessing`：拿不准 / 大概推断
   - `unknown_unreadable`：完全不会 · 看不懂题干
   - `unknown_unsolvable`：完全不会 · 看懂但不会做
   - 原生 JS：切到 `unknown_unreadable` 或 `unknown_unsolvable` 时，自动清空并禁用该题选项 input；切回 `sure` 或 `guessing` 时重新启用选项 input。
5. 门控解析：题目区结束后有一个 `.quiz-check` 面板与“查看结果与解析（仅本页）”按钮；解析为 `hidden` 的 `.answer-analysis`，仅在点击后全部揭示（正确选项字母/文本、逐项 `note`/误区、整题 `explanation`），并显示“答对 X / Y 题”的本地结果。未作答和“完全不会”不计分；再改选项或把握度会立即隐藏结果，下次再查看。此过程不改后端画像、不需登录。
6. 页面底部“本地导出 · 用于提交”卡片：两个按钮“下载反馈 JSON”（`Blob` + `<a download>`）与“复制反馈 JSON”（`navigator.clipboard.writeText`，带降级 `textarea` 复制方案），以及终端命令提示：`python -m cognitive_engine feedback submit --file <下载的文件路径>`。仅当开头两项难度自评都填时 JSON 才带 `difficulty_ratings`；按内容指纹附加静态资源版本，纯本地导出不依赖网络。`site.js` 自身不发起 fetch/XHR；云社区登录与提交放在独立的 `community.js` 与 Cloudflare Worker 路径中。

### 15.3 视觉、公式与本地验证

- 独立编辑设计，不沿用个人主页或旧临时样式：纸墨/朱砂的观测台年鉴语言（暖纸浅色与 `prefers-color-scheme` 深色两套 token、零圆角细线网格、衬线标题、等宽目录与图版编号、字号与数值使用等宽数字），私有栏宽约 `44rem`、行高 1.8、系统中文衬线/黑体与随站分发的站名楷体子集、不依赖外部字体 CDN、移动端流式布局与 ≥44px 触控热区、代码/表格横向滚动、语义化标签与跳转正文链接。全站页眉为「主站鸟居 + 全人類の緋想天」—竖线—Horizons 标识；页脚保留主站署名/格言与 Horizons 版本信息；设置单色太阳-水平线 SVG favicon；首页图版 01 为内联矢量图模板，全站固定复用同一图版（404 使用静态错误变体），不会按文章/日期每次重绘或落盘。
- Markdown：`markdown`（`extra`, `toc`, `sane_lists`）+ `pymdownx.arithmatex`（`generic: true` 保护 LaTeX 下划线）→ `nh3` 白名单消毒（允许排版/表格/代码/折叠标签，禁 script 与事件属性，外链 `rel="noopener noreferrer"`）。
- 公式：本地 `static/vendor/katex/`（CSS、JS、auto-render 与字体，附 KaTeX MIT LICENSE），离线可用。
- 本地只读服务器：`CLI serve`（标准库 `ThreadingHTTPServer` + `SimpleHTTPRequestHandler(directory="site")`，绑定 `127.0.0.1`，不支持 POST），配 `scripts/verify_local_site.py` 起临时端口服务器用 `httpx` 请求 5 类页面与静态资源断言 HTTP 200 与关键节点存在，并用 `linkcheck.py` 验证全站内部链接零断链。

---

## 16. 配置与环境变量抽象（更新 v1.1 配置项）

`config/settings.yaml` 关键配置（已更新客观题与私有仓部分）：

```yaml
runtime:
  timezone: "Asia/Shanghai"
  recent_window: 30
  save_full_contexts: true              # 只写入私有仓 runtime/.../contexts/

private_state:
  dir: ""                               # 建议通过环境变量 CE_PRIVATE_STATE_DIR 指定（必须在公开仓库外部）
  repo: ""                              # 远端私有仓名（如 Hisou-Tenshi/cognitive-evolution-engine-state），Phase 6 填
  auto_push: true                       # 本地提交反馈/状态后是否自动 push 私有仓（失败保留本地并记录 pending）
  git_sync_timeout_seconds: 60
  git_max_retries: 2

llm:
  provider: "openai_compatible"
  base_url: "https://api.openai.com/v1"
  model: ""                             # 用户配置或环境变量 LLM_MODEL
  temperature: 0.4                      # 可设 null 兼容推理模型
  max_output_tokens: 32768             # 推理模型（如 deepseek-v4.1-flash）思考 token 计入上限，8192 会截断长文输出
  timeout_seconds: 300                 # 单次 HTTP 请求读超时；长上下文修订输出需要更长等待；可用 LLM_TIMEOUT_SECONDS 覆盖
  stream: true                          # 默认使用 OpenAI 兼容 SSE 流式；可用 LLM_STREAM=false 显式关闭
  first_token_timeout_seconds: 60       # 首个可见输出（content/reasoning/refusal/tool_calls）的等待上限；超时立即中止并退避重试
  max_retries: 2                       # 仅 provider 层：瞬时 HTTP/网络错误指数退避重试；可用 LLM_MAX_RETRIES 覆盖
  supports_json_schema: true
  fallback_to_default: true            # 基础 llm（DeepSeek）作为全阶段第一顺位兜底
  # 按阶段独立模型/供应商路由（Phase 3 配置层已实现，Phase 4 接入各 Agent）：
  # 每项可含 provider / base_url / model / temperature（显式 null 表示省略该参数）/ api_key_env（环境变量名，禁止直接写 api_key）
  # 若覆盖 base_url 导致 host 改变但未指定 api_key_env，resolve_stage_llm 抛 ConfigError 防跨站泄露默认 Key。
  stage_overrides: {}
  # 示例（Phase 4）：
  # stage_overrides:
  #   writer: {provider: "deepseek", base_url: "https://api.deepseek.com/v1", model: "deepseek-chat", api_key_env: "DEEPSEEK_API_KEY", temperature: null}
  #   reviewer: {provider: "openai_compatible", base_url: "https://api.example.com/v1", model: "review-model", api_key_env: "REVIEW_API_KEY"}
  pricing: {input_per_million: null, output_per_million: null}

embedding:
  provider: "openai_compatible"
  base_url: "http://127.0.0.1:11434/v1"
  model: ""
  dim: 2560
  send_dimensions: true                # 显式传 dimensions=dim（Qwen 实测支持 1536/2048/2560；当前采用 2560，切换维度需重建索引）
  batch_size: 32
  timeout_seconds: 60
  max_retries: 2

budgets: {max_total_llm_calls: 140, max_total_tokens: 4000000, max_cost_usd: 2.0}

selection:
  weights: {w_long: 0.16, w_recent: 0.20, w_know: 0.20, w_inter: 0.10, w_nov: 0.20, w_mode: 0.14}
  nov_beta: 0.6
  det_novelty_alpha: {sem: 0.5, kw: 0.2, dom: 0.3}
  mode_targets: {deepening: 0.25, adjacent: 0.25, interdisciplinary: 0.25, frontier: 0.25}
  cold_discipline_threshold: 0.03
  allow_new_case_only: false

candidates:
  target_count: 10
  min_valid_count: 3
  dedup_max_judge: 10
  recall_top_k: {article_title: 5, article_summary: 5, concept_description: 8, topic_description: 5}
  zpd_top_k: 3

planner: {max_replan: 1}

assessment:                             # 客观题出题与判分配置（新增/替代原固定三题配置）
  min_count: 4
  max_count: 8
  target_count: 6
  dimension_weights: {concept: 0.35, mechanism: 0.35, transfer: 0.30}
  multiple_choice_probability: 0.35
  multi_select_partial_credit: false

feedback:                               # 画像 Beta 更新参数（固定代码）
  prior_alpha: 2.0
  prior_beta: 2.0
  base_weight: 0.8                      # sure 正常作答单题权重
  unknown_unsolvable_weight_factor: 0.5 # “看懂但不会做”折扣因子 → 实际 w=0.4
  # guessing 与 unknown_unreadable 与未作答对掌握度的权重恒为 0（代码写死，不开放配置误开导致蒙对涨分）
  max_weight_per_question: 0.8
  max_weight_per_article: 2.0
  confidence_half_saturation: 5.0
  recent_signal_window: 20              # 计算 guessing_ratio / unreadable_ratio 的近期反馈样本窗口
  unreadable_ratio_threshold: 0.3       # 触发 plain_language_emphasis 的 unreadable_ratio 阈值
  guessing_ratio_threshold: 0.4         # guessing 直觉不稳信号阈值
  signal_min_samples: 5                 # 触发比率信号的最小近窗样本数
  low_confidence_band_ceiling: 0.2      # confidence_overall < 此值判为 low 带并限制六维上限

review:
  max_revision_rounds: 24
  on_exhausted: "abort"
  min_article_chars: 2200
  max_article_chars: 12000

research:
  web_search_provider: "tavily"        # none | tavily（已启用，配置 TAVILY_API_KEY；缺失时自动跳过）| brave（预留未实现）
  tavily_search_depth: "basic"         # basic | advanced（basic 更省免费额度：rpm 100 / 月 1000）
  deepseek_search_enabled: false       # 最终通用搜索兜底：DeepSeek 付费搜索（默认关闭，配置端点/模型/Key 后启用）
  deepseek_search_endpoint_url: ""
  deepseek_search_model: ""
  deepseek_search_api_key_env: "LLM_API_KEY"
  max_search_queries: 8                # 单轮查询上限
  max_run_search_queries: 24           # 运行级（含重规划）累计查询硬顶
  max_results_per_query: 8
  max_pages_to_fetch: 15               # 单轮抓页上限
  max_run_pages_fetched: 45            # 运行级（含重规划）累计抓页硬顶
  max_kept_sources: 12
  min_verified_sources: 4
  min_foundational_sources: 1
  min_evidence_sources: 1
  max_chars_per_source: 8000
  max_total_material_chars: 60000
  fetch_timeout_seconds: 15
  crossref_mailto: ""
  allowed_domains_priority: ["plato.stanford.edu", "www.scholarpedia.org", "ocw.mit.edu", "www.britannica.com"]

site:
  title: "Cognitive Evolution Engine"
  domain: ""
  base_url: ""
  base_path: ""

git:
  public_auto_commit: false             # 本地默认不自动 git 提交；Actions 中显式开启
  public_push: false
```

- **`config/env.py`** 集中管理全部环境变量（业务代码不直接 `os.getenv`）：
  - 密钥类：`LLM_API_KEY`、`EMBEDDING_API_KEY`、`TAVILY_API_KEY`、`BRAVE_API_KEY`；`PRIVATE_STATE_REPO_TOKEN` 在 Actions 中供 git/checkout 使用，Python 内部仅将其登记进 `SensitiveDataRegistry` 做脱敏（不把 token 拼进 remote URL）。
  - 路径/仓库配置：`CE_PRIVATE_STATE_DIR`（私有状态目录）、`CE_PRIVATE_STATE_REPO`（远端私有仓名覆盖）。
  - 非密一般配置覆盖：`LLM_BASE_URL`、`LLM_MODEL`、`LLM_PROVIDER`、`EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`EMBEDDING_DIM`、`CE_TIMEZONE`、`CE_MAX_COST_USD` 等（在 `env.py` 中用映射表 `{env_name: (yaml_dotted_path, caster)}` 集中声明，由 `core/config.py` 统一覆盖）。
  - 安全约束：`embedding` 默认不继承 `llm` 的 Key（防跨厂商发错密钥）；仅当 `embedding.inherit_llm_key: true` 且 `embedding.base_url` 与 `llm.base_url` 的 host 完全一致时才允许复用。
  - **按 Agent 的扁平覆盖（`.env.example` 已列全）**：`config/env.py` 的 `STAGE_ENV_PREFIXES` 定义 7 个角色前缀 `EXPLORER` / `PLANNER` / `ZPD` / `RESEARCHER` / `WRITER` / `REVIEWER` / `KNOWLEDGE_UPDATER`；每个前缀支持 `PROVIDER` / `BASE_URL` / `MODEL` / `API_KEY` / `TEMPERATURE`（支持 `null`）/ `MAX_OUTPUT_TOKENS`。`load_settings` 在读取 `.env`/进程环境后把它们合并为 `llm.stage_overrides.<role>`（空值忽略，只填 `API_KEY` 时沿用基础端点和模型）；`<PREFIX>_API_KEY` 只把变量名写入 `api_key_env`，密钥值保留在 `Settings._environ`，不序列化。`daily-run.yml` 的 Run 步骤同时透传这 42 个同名可选 GitHub Secrets。
  - **本地 `.env` 自动加载（v1.2 已实现于 `core/config.py`）**：纯标准库 `parse_dotenv`（支持注释、`export ` 前缀、单/双引号值、行内注释、忽略非法键名），`load_settings` 默认 `load_dotenv=True` 自动读取仓库根 `.env`（也可传 `dotenv_path` 指定路径），合并优先级为 **进程 `os.environ` > `.env` > `settings.yaml`**；当显式传入 `environ=...`（如测试传 `environ={}`）时**完全不读取 `.env` 与宿主进程环境**，保证测试确定性隔离。无需 `python-dotenv` 依赖；`.env` 在 `.gitignore` 中忽略，`.env.example` 提供模板。
  - 合并后的环境映射保存在 `Settings` 的 `PrivateAttr`（不参与序列化或 `repr`），供 `settings.resolve_stage_llm(stage)` 解析阶段级 `api_key_env` 使用；解析出的 `LLMSettings` 中 `api_key` 仍为 `SecretStr`。

---

## 17. 依赖清单

构建后端 `hatchling`；Python `>=3.13,<3.14`。

运行时直接依赖（10 个，无 Web 框架/ORM）：
- `pydantic>=2.10,<3`、`jsonschema>=4.23,<5`、`PyYAML>=6.0,<7`、`Jinja2>=3.1,<4`、`httpx>=0.28,<1`、`numpy>=2.1,<3`、`markdown>=3.7,<4`、`pymdown-extensions>=10.14,<11`、`nh3>=0.2.21`、`faiss-cpu>=1.11,<2`（Phase 3 新增，向量精确内积检索；`requirements.txt` 与 `pyproject.toml` 保持同步并有测试校验）。
（题目乱序、Beta 数学、判分、加权统计、随机种子全部用 Python 标准库 `math`/`random`/`hashlib` 完成，零额外依赖。）

开发依赖（`dev` extra）：`pytest>=8.3,<9`、`pytest-cov>=6.0,<7`、`ruff>=0.9`。

前端无 npm 依赖；KaTeX 采用本地 vendor 静态文件（附 MIT LICENSE）。

---

## 18. 测试与质量保证计划（更新客观题与隐私测试）

| 测试文件（规划） | 重点断言（全部 Mock / 离线，不调真实付费 API） |
|---|---|
| `test_taxonomy.py` / `test_keywords.py` | 标签合法性、父子归属、跨学科权重归一；关键词 NFKC/别名映射/合并不冲突 |
| `test_coverage.py` | 多标签分数分摊守恒（总和 = N，窗口总和 = min(N,W)）；长短期窗口正确；空历史不除零 |
| `test_scoring.py` / `test_feedback_isolation.py` | 选题权重和校验、分项单调性、S(c)∈[0,1]、模式赤字方向；**极端相反 DomainProfile（全高 vs 全低）选中主题与分数完全一致；AST 检查 `selection/` 不 import feedback** |
| `test_retrieval.py` / `test_dedup.py` | Mock 向量余弦 Top-K、`text_hash` 缓存命中、模型/dim 变更拒读；5 类判重映射、`fully_covered` 排除、幻觉重合 ID 剔除、不凭相似度直接删候选 |
| `test_question_plan.py`（新增） | 同种子完全可复现；默认目标 6 题且 ∈ [4,8]；`concept/mechanism/transfer` 三维全覆盖；按 `multiple_choice_probability` 随机分配单/多选 |
| `test_question_gates.py`（新增） | 单选非 4 选项/非 1 正确项被拒；多选只有 1 正确项或全部选项皆正确（全选投机）被拒；重复选项文本被拒；干扰项缺 `misconception` 被拒；选项确定性乱序后 `correct_option_ids` 指向不变且分布统计均匀 |
| `test_grading.py`（新增） | 单选对/错/空判分；多选全对=1、漏选=0、多选=0、全选=0（严格模式）；用户提交伪造 `is_correct` 字段被忽略；`unknown_*` 携带选项被代码忽略选项 |
| `test_feedback.py`（防幻觉核心测试） | **勾 `guessing` 且蒙对 → μ、C、α、β 完全不变**（只加 guessing 信号计数）；勾 `unknown_unreadable` → μ 与 C 完全不变（unreadable 计数增加）；勾 `unknown_unsolvable` → μ 只小幅下降（如 0.5→0.455）且符合封顶；空答完全零变化；单篇权重封顶 2.0 生效；跨学科标签分摊总权重守恒；**相同答案重复导入（即使导出时间不同）因内容哈希幂等而不重复加分** |
| `test_zpd.py` | 低置信度 C<0.2 时术语/引入速度上限约束；`unreadable_ratio` 高时附加直白表达约束；ZPD 不改探索分 |
| `test_knowledge.py` | Delta 事务 Apply、同名概念去重、ID 校验、先修边 DFS 无环拒绝成环、Delta 归档 |
| `test_schemas.py` | 所有实体合法/非法用例、Draft 2020-12 导出一致性 |
| `test_budget.py` / `test_state_resume.py` | 预算超限阻断、重启继承 token 台账；401 不重试、503 限次退避；`--resume` 与 `--from-stage` 下游失效正确；**跨仓对账：公开已提交 + 私有 running 中断 → 启动自动补 completed 且不重复发布；公开索引判重保证每日最多一次** |
| `test_atomic_publish.py` | Staging 门禁失败公开目录哈希零变化；第 3 次 rename 注入异常自动回滚；`kill` 残留 journal 启动恢复 |
| `test_state_sync.py`（新增） | `private_state_dir` 位于公开仓库内时拒绝运行（防隐私落公开库）；私有 git 同步只 `add feedback runtime`；私有 push 失败保留本地一致状态并记录 `pending`；白名单检查拦截 `git add .` |
| `test_privacy_logging.py`（新增） | **蜜罐测试**：模拟用户私有备注、伪造 PAT/API Key、URL 内嵌 token、git stderr 报错、HTTP 400 响应体回显 → 捕获所有 stdout/stderr/logging，断言 0 泄露；日志 API 传入非白名单字符串字段被替换为 `[SUPPRESSED]`；JS 源码静态检查无 `fetch(`/`XMLHttpRequest` |
| `test_html_render.py` | 5 类页面生成、XSS 消毒（script/onerror 清除）、LaTeX 下标不被破坏、未声明引用拦截、内部链接零断链；客观题 radio/checkbox 名称与选项 value 正确、4 态信心标记齐全、解析折叠存在 |

端到端 Mock 测试场景（`test_pipeline_mock_e2e.py`）：一次通过、两轮修订通过、超轮 abort 与 `awaiting_approval`、全候选重复触发仅 1 次 replan、研究来源不足顺位 replan 1 次、Dry Run 对公开与私有正式目录哈希 100% 零改变。

---

## 19. 主要风险与缓解措施

| 风险 | 缓解措施 |
|---|---|
| **蒙对/乱猜污染能力画像** | 客观题代码判分 + 用户声明 `guessing` 权重硬置 0（代码写死不可被 LLM 改）+ 内容哈希幂等防重复提交刷分 + 选项代码乱序消除答案位置规律 |
| **多选题“全选 ABCD”蒙对** | 判分默认严格全对制；出题硬门禁要求正确项数 ∈ [2, N-1]（至少 1 个错误干扰项，全选必错） |
| **看不懂题干被误判为“知识差”** | 单列 `unknown_unreadable`：对 μ 权重 0 不惩罚知识，只累加 `unreadable` 表述信号驱动后续教学白话化 |
| **Token 泄露或权限过大** | 只用 Fine-grained PAT（仅授权单一私有仓 `Contents: Read and write`）；存 GitHub Secrets；子进程强制捕获过滤 `https://***@`；日志四层 PrivacyGuard + 蜜罐测试 |
| **Actions 误把私有目录提交进公开仓** | 私有仓 `private_state_dir` 本地强制在公开仓外部；CI 检出 `.private-state` 后立即写 `.git/info/exclude` + 启动检查 `git ls-files`；所有 git add 只走显式白名单且 commit 前断言 `git status --porcelain` 全属白名单；发布门禁与收尾审计扫描公开文件不含私有模式 |
| **跨仓提交中途崩溃不一致** | 文章/知识/索引/网站全在公开侧一次原子交换；私有 RunState 通过公开 Article 中的 `run_id`/`publish_date` 对账自动补偿恢复；每日防重以公开文章表为主依据 |
| **静态网页源码能看到答案** | 折叠 `<details>` 防无意剧透；判分严格在 Python CLI 端做，不依赖前端；不设置分数排行榜降低作弊动机（符合“不是考试系统”定位） |
| 兼容 API 对 JSON Schema / temperature 差异 | `temperature: null` 支持；`response_format` 三级有界降级 + 1 次修正重试 |
| 论文网页反爬 403 / 引用幻觉 | Crossref DOI 与标题核验、书目元数据代码覆盖、OpenAlex 摘要兜底、`access_level` 分级限制具体数字引用、白名单 `source_id` 校验 |
| 知识图谱先修边成环或标签膨胀 | 代码 Apply + DFS 无环检查 + 名称/别名注册表 + 关键词近义确认合并 |
| KaTeX 本地 vendor 增加仓库体积 | 仅 vendor 必需 minified CSS/JS 与 woff2 字体（约 1~3MB），附 MIT LICENSE，不进 git 二进制 LFS 复杂度 |

---

## 20. Phase 1 设计确认状态与剩余待办确认项

以下核心事项**均已由你确认或按你的指令写入**：
1. ✅ 选题与 ZPD/TeachingSpec 严格分离边界。
2. ✅ 隐私数据放额外私有仓库，通过 Token 同步到 Actions 环境，Actions 日志多层防泄露。
3. ✅ 客观题（单/多随机、默认目标 6 题可配 4~8 题）+ 四态把握/不会标记（含“看不懂题干”与“看懂不会做”区分）防蒙对幻觉。
4. ✅ KaTeX 本地 vendor。
5. ✅ 公开与私有远端仓库均延迟到 Phase 6 经确认后创建。
6. ✅ 默认出题参数：目标 **6 题**（硬校验 4~8 题），多选概率 **35%**，多选默认严格全对得分（代码支持可配 `multi_select_partial_credit` 漏选半分模式，默认关闭）。
7. ✅ Phase 2 完成时本地 `git init` 并做**一次仅本地初始 commit**（不加 remote、不 push）。

## 21. Phase 3 已落地的确定性模块索引（v1.2）

| 包 | 模块 | 职责与关键实现 |
|---|---|---|
| `selection/` | `taxonomy.py` | 受控学科/小类标签合法性、父子归属校验、`normalize_discipline_weights`（精确残差归一使总和严格 = 1）、`validate_article_tags` |
| `selection/` | `keywords.py` | NFKC 规范化、别名映射、`keyword_jaccard`、字符 n-gram Jaccard、`suggest_keyword_merges`（只提议不自动合并） |
| `selection/` | `coverage.py` | 多标签 `discipline_weights` 分数分摊守恒（`sum C(d) = N`）、`(publish_date, article_id)` 确定性排序与近期窗口、转 `ExplorationState` |
| `selection/` | `scoring.py` | 唯一选题打分事实源：`S(c)`、`mode_deficit`、`discipline_undercoverage`、`deterministic_novelty`、LLM 分值越界拒绝 |
| `selection/` | `policy.py` | `attach_scores`、`rank_eligible_candidates`（平局按 `candidate_id`）、`next_ranked_candidate`（支持 `excluded_ids` 供有界重规划跳过） |
| `knowledge/` | `graph.py`, `apply.py`, `store.py` | 先修闭包 BFS / 无向 2 跳子图、`relation_from_proposal` 方向转换、`apply_knowledge_delta` 原子纯函数 Apply（悬空映射抛错不改原状态、不可解析关系端点跳过、先修环/词条冲突由 Registry 验证器拦截）、`KnowledgeStore` 文件锁与原子落盘 |
| `knowledge/` | `question_plan.py` | 种子化 `question_plan`（三维保底+加权抽取+多选概率）、`finalize_draft_question`（硬门禁、`o1..oN` 规范化、按 `article_id:question_id` 种子确定性乱序且 `option_id` 不变） |
| `knowledge/` | `articles.py`, `zpd.py` | `ArticleStore`（原子读写、`.articles.lock`、`verify_index_consistency`、`rebuild_index`）；`build_teaching_spec`（`confidence_overall < 0.2` 强制 `low` 带并限六维 ≤3；`unreadable_ratio` 信号驱动 `plain_language_emphasis`，允许读画像但与 `selection/` 隔离） |
| `retrieval/` | `store.py`, `similarity.py`, `service.py`, `dedup.py` | FAISS+SQLite 索引与自愈（§8）、`RecallPacket` 四库召回、`apply_dedup_decisions`（幻觉重合 ID 剔除、代码状态映射） |
| `feedback/` | `grading.py`, `update.py`, `store.py`, `explain.py` | 客观判分与全量预检（伪造字段/非法选项拒绝且零文件写入）、四态权重矩阵 Beta 更新与多学科权重封顶守恒、时间戳无关内容哈希幂等 `FeedbackStore`（权限 `0o600` + 私有目录边界强制）、`build_pre_generated_review`（零 LLM 讲解组装） |

测试现状（Phase 3 收尾实测）：全量 pytest **86 passed**（全程离线 Mock，不调用真实 DeepSeek/Qwen 接口），总覆盖率 **92%**，`ruff check` 全绿；已导出 **22 个** JSON Schema 文件至 `schemas/` 并用 `Draft202012Validator` 校验。

---

## 22. Phase 4 已落地的 Agent 工作流与有限 DAG（代码为准）

### 22.1 7 个 Agent、Prompt 文件与 11 个调用键

Phase 4 已实现全部 7 个 Agent（`src/cognitive_engine/agents/`），对应 7 个 Prompt 文件（`config/prompts/`，每个文件按 `## explorer_hints` 等二级标题分节，由 `AgentStage` 提取对应小节作为 system 指令）：

| Agent 类（模块） | Prompt 文件 / 小节 | 方法 | LLM 调用键（`stage=`） | 硬顶 | 代码收尾与门禁 |
|---|---|---|---|---|---|
| `ExplorerAgent`（`explorer.py`） | `explorer.md` / `explorer_hints` | `propose_exploration_hints` | `explorer_hints` | 4 | 清洗非法学科/小类与非法 mode 键 |
| `ExplorerAgent` | `explorer.md` / `explorer_candidates` | `generate_candidates` | `explorer_candidates` | 8 | 学科/模式校验、关键词 3~8 归一、frontier 非冷门降级 adjacent、slug/ID 兜底；不足 `min_valid_count` 最多补 2 次（`allow_supplement=False` 时不补） |
| `PlannerAgent`（`planner.py`） | `planner.md` / `value_assess` | `assess_candidates`（每批 ≤15） | `value_assess` | 6 | post_validator 强校验候选 ID 集合无遗漏/多余/重复；Schema 将模型常见的平铺评分自动规范为嵌套 `scores`，落盘形态不变 |
| `PlannerAgent` | `planner.md` / `dedup_judge` | `judge_duplicates` | `dedup_judge` | 6 | 核对候选 ID 集合；`overlapping_article_ids` 过滤到召回白名单 |
| `ZPDAssessorAgent`（`zpd_assessor.py`） | `zpd_assessor.md` / `zpd` | `assess` | `zpd` | 3 | `build_teaching_spec` 应用 low 置信度上限与 `plain_language_emphasis`；`in_zpd=False` 不淘汰选题 |
| `PlannerAgent` | `planner.md` / `learning_plan` | `build_learning_plan` | `learning_plan` | 24 | 输出 Schema 校验；不改选题标签/权重；Writer 的紧凑证据重校准也计入本阶段（初始/重规划 + 首次与后续审查触发的修正、结构修复与回退余量） |
| `ResearcherAgent`（`researcher.py`） | `researcher.md` / `research_plan` | `plan_research` | `research_plan` | 4 | 查询清洗补齐；域名/seed_urls 经 `is_safe_public_url` SSRF 清洗 |
| （Researcher 纯代码步骤） | 无 LLM | `collect_materials` | —（0 LLM） | 0 | 检索+核验+预算切片；不足时不产出 LLM 材料包 |
| `ResearcherAgent` | `researcher.md` / `research_synthesize` | `synthesize` | `research_synthesize` | 8 | `materials.sufficient=False` 直接不调 LLM；来源 ID 白名单过滤、空来源点丢弃、mechanisms/causal_chains 为空触发 ≤1 次外层修正；`SourcedPoint.text` 同义键映射与超额列表尾部裁剪不绕过必填/来源核验 |
| `WriterAgent`（`writer.py`） | `writer.md` / `writer` | `write` / `revise` / `recalibrate_plan` | `writer`（重校准计 `learning_plan`） | 32 | `publishing/gates.py::check_draft_hard_gates`（长度、题数、question_plan 一致、`finalize_draft_question`、引用白名单、隐私子串门禁）；含 24 轮修订与契约修复/回退余量 |
| `ReviewerAgent`（`reviewer.py`） | `reviewer.md` / `reviewer` | `review` | `reviewer` | 36 | `enforce_review_overrides`：12 项 checks 任一 False / critical issue / `strong` 文献综述 / 预期题缺失或 `aligned=False` → 强制 `verdict="revise"` 并写 `code_override_reason`；格式/契约修复不增加审核轮次；含结构修复与回退余量 |
| `KnowledgeUpdaterAgent`（`knowledge_updater.py`） | `knowledge_updater.md` / `knowledge_updater` | `summarize` | `knowledge_updater` | 4 | `sanitize_knowledge_delta` 剔除未知 ID/非受控学科/自环与先修成环边（含贪心模拟顺序）；`apply_clean_delta` 纯内存调 `apply_knowledge_delta` |

默认一次通过（3 个 ZPD 候选、无修订无重规划）恰为 **13 次 LLM 调用**（`zpd`×3，其余各 1）。11 个阶段硬顶之和为 **135**（explorer_hints 4 / explorer_candidates 8 / value_assess 6 / dedup_judge 6 / zpd 3 / learning_plan 24 / research_plan 4 / research_synthesize 8 / writer 32 / reviewer 36 / knowledge_updater 4），全局默认 `max_total_llm_calls=140`（余 5 次共享余量），另设 `max_total_tokens=4000000` 与 `max_cost_usd` 全局硬顶。与早期版本相比，2026-12-25 多次上调预算以容纳不稳定中转站：全局调用 72→140、Token 900000→4000000、修订上限 6→24、Writer/Reviewer 阶段硬顶 12→32/36，用于覆盖计划重校准、长上下文修订、瞬时 HTTP 重试、结构修复及基础模型回退。`zpd` 仍是“最多 3 个候选各评估一次”的硬顶；第 3 次调用后尚未评估的候选跳过，使用确定性教学规格兜底（`zpd_diagnostics.json` 记录原因）。

### 22.2 三级模型路由（调用键 → 角色回退 → 默认 `llm`）

`Settings.resolve_stage_llm(stage_key)` 解析顺序：`llm.stage_overrides[stage_key]` → 角色回退键（`STAGE_ROLE_FALLBACKS`：`explorer_hints`/`explorer_candidates`→`explorer`；`value_assess`/`dedup_judge`/`learning_plan`→`planner`；`research_plan`/`research_synthesize`→`researcher`；`zpd`→`zpd`；`writer`/`reviewer`/`knowledge_updater` 同名）→ 默认 `llm` 配置。

- `LLMStageOverride` 支持 `provider`、`base_url`、`model`、`temperature`（含显式 `null`）、`api_key_env`、`max_output_tokens`。
- 上述覆盖既可在 `settings.yaml` 手写，也可用扁平环境变量按 Agent 配置（优先级：显式 `overrides` 参数 > `.env`/进程环境 > YAML）：`EXPLORER_*` → `explorer`（覆盖 `explorer_hints`、`explorer_candidates`）、`PLANNER_*` → `planner`（覆盖 `value_assess`、`dedup_judge`、`learning_plan`）、`ZPD_*` → `zpd`、`RESEARCHER_*` → `researcher`（覆盖 `research_plan`、`research_synthesize`）、`WRITER_*` → `writer`、`REVIEWER_*` → `reviewer`、`KNOWLEDGE_UPDATER_*` → `knowledge_updater`。字段后缀为 `PROVIDER` / `BASE_URL` / `MODEL` / `API_KEY` / `TEMPERATURE` / `MAX_OUTPUT_TOKENS`；空值忽略；`API_KEY` 仅登记 `api_key_env=<PREFIX>_API_KEY`。完整模板见 `.env.example`。
- 返回副本 `stage_overrides={}` 防二次叠加；修改 `base_url` 导致 host 变化时必须显式指定 `api_key_env` 且对应环境变量已设置，否则抛 `ConfigError`（绝不把默认 Key 发往第三方 host）。

**全阶段 LLM 兜底顺序**

1. 优先使用阶段或角色专属配置。若该角色配置了 `EXPLORER_SECONDARY_*`（目前仅 `explorer_secondary` 角色层），紧随该角色专属配置之后优先尝试；key 留空则跳过。
2. 随后回退到基础 `llm`。默认开启 `LLM_FALLBACK_TO_DEFAULT`，专属配置解析失败或运行失败时回退到基础 `llm`。
3. 基础配置失败后尝试 `LLM_SECONDARY_API_KEY`。仅填 key 时沿用基础地址和模型，也可通过 `LLM_SECONDARY_BASE_URL` 和 `LLM_SECONDARY_MODEL` 单独指定。key 留空则跳过。
4. 如设置了 `LLM_EMERGENCY_FALLBACK_ROLE`，再尝试对应角色。本地默认未设置，daily-run 默认选择 `planner`。
5. 最后尝试 `DEEPSEEK_OFFICIAL_API_KEY`，只请求 [DeepSeek 官方 API](https://api-docs.deepseek.com/)，默认模型为 `deepseek-v4-pro`，可用 `DEEPSEEK_OFFICIAL_MODEL` 覆盖。官 key 留空则跳过。

相同供应商、地址、模型和 key 的线路只保留一次，同模型的不同 key 可独立接替。若其他线路也配置了官 key，则移除这些线路，仅保留最后的官方直连。每层单独执行有界重试，成功立即返回。切换原因记录在 `AgentStage.fallback_log` 中，日志不记录 key。所有尝试共享阶段和全局预算，遇到 `BudgetExceededError` 立即停止。

### 22.3 预算记账唯一入口与重试优先级（重要不变量）

- **真实模型输出容错（Phase 5 增强）**：`OpenAICompatibleLLMProvider` 在 Pydantic 校验失败且**所有错误均为 `extra_forbidden`**（模型多输出未知字段）时，递归剥离未声明字段后重新校验；若仍缺必填字段或类型错误则照常失败（绝不掩盖真实契约错误）。`ResearchDossier` 的 `list[str]` 字段（`intuitive_analogies`/`controversies`/`boundary_conditions`/`common_misconceptions`）在进入模型前将对象/标量项安全拼成字符串（例如 `{"analogy":"...","boundary":"..."}` → `"...；..."`），对应 Prompt 也明确要求纯字符串数组。

- `OpenAICompatibleLLMProvider.complete_structured` 在每次 HTTP 200 响应后、JSON 解析前调用 `budget.pre_check_llm`（尝试前）与 `budget.record_llm_usage`（响应后）；`ScriptedMockLLM` 绑定 `budget` 时同样只在成功响应后记 `record_llm_usage`（Schema 失败前不记成功用量，但已预检额度）。
- `AgentStage` **绝不自行重复调用 `record_llm_usage`**；注入的 `client_factory` 返回对象若有 `budget` 属性会被绑定到运行级 `self.budget`。因此同一 Run 内多次尝试与外层 Schema 重试的用量不会重复或漏记。
- 重试优先级：**`BudgetExceededError` 永不重试**；外层 Schema/契约/post_validator 失败最多 2 次尝试（初稿 1 + 修正 1，第二次可能直接被阶段/总量硬顶拦截为 `BudgetExceededError`，测试已覆盖）；瞬时 HTTP/网络错误只在 `OpenAICompatibleLLMProvider._post_chat` 内以 `run_with_retries(max_retries=settings.max_retries, base=1s, max=20s)` 重试，耗尽后 `RetryableError` 切换至下一条可用线路；`ModelRefusalError`（HTTP 200 的 `message.refusal`、`finish_reason=content_filter`、或短非 JSON 中英文自然语言拒绝）与 `FatalError`（401/403/404 等）、`ConfigError` 立即抛出/回退，不耗尽重试。合法的 JSON 字段中出现“抱歉/无法协助”等字眼绝不被误判为拒绝。拒绝文本只在内存中用于判别，不写入异常、日志或 `fallback_log.reason`。

### 22.3.1 流式、首字超时与协议降级（2026-12-25）

- **默认流式**：`llm.stream=true` 时 `_post_chat` 以 `stream=true` + `stream_options.include_usage=true` 发请求，把 SSE `data:` 事件中的 `content` 分片拼回一次完整 Chat Completions 响应；`reasoning_content` 单独聚合保留（不混入最终 JSON），`refusal`、`finish_reason`、`usage` 与请求/响应 ID 照常进入下游解析和预算记账。仅角色声明、空 delta 或 SSE 注释心跳不算首个可见 token。
- **首字超时**：`first_token_timeout_seconds`（默认 60 秒，`LLM_FIRST_TOKEN_TIMEOUT_SECONDS` 覆盖）自本次尝试发起计时，不因 role-only 事件或心跳重置。HTTP 请求（含中转网关缓冲的 response headers 与首 token 等待）在独立 worker 线程执行，主线程按 `first_token_timeout_seconds` 限时等待首个可见输出；无可见首 token 到点立即标记中止、把 partial 保存在本次 raw 文件并抛 `RetryableError`，按 `LLM_MAX_RETRIES` 做 1s 起、上限 20s 的指数退避后试下一次，耗尽才走既有 Agent 层基础模型回退。有首 token 后若中途超时/传输断开、无 `finish_reason` 且无 `[DONE]`、或结束仍无任何完成输出，也按可重试失败保存 partial 并丢弃该次拼接内容，下一次只用新尝试的完整输出，绝不拼接两次残缺文本。
- **网关兼容降级**：有些网关拒绝 `stream_options`，此时只在本次有界调用内去掉该选项并继续流式（可能无 usage，后续按估算记账）；只有 HTTP 400/422 明确拒绝 `stream`/流式参数时才把本次（以及同一 `_post_chat` 内的后续重试）改为普通 JSON 请求。`response_format`/schema 不兼容仍优先走既有 `json_schema → json_object → prompt` 格式降级，不误判成流式不支持。HTTP 200 却忽略 `stream=true` 返回普通 JSON completion 时直接兼容解析。401/403/404 等继续立即 FatalError/基础回退；HTTP 200 的流式 refusal/content_filter/拒绝文本仍立即 `ModelRefusalError`，不重试。
- **观测与隐私**：每个 HTTP attempt（含被拒/中途断开/协议降级）都有私有 raw JSONL 与 `engine.log` 运维元数据；正常流式日志记录首字延迟、完成耗时、chunks、字符数和 usage 是否记录。测试覆盖 SSE 拼装/reasoning/usage、raw 逐字落盘且不含 prompt、`stream_options` 降级、流式不支持降级、role-only 首字超时重试、中途断开丢 partial、无结束标记截断重试和拒绝不重试；可运行 `pytest tests/test_providers.py -q`。

### 22.4 Context Assembly 与画像隔离（`core/context.py`）

- `ContextAssembler` 为各阶段组装最小工作集并执行 token/字符预算截断；`context_to_json` 序列化、`context_token_size` 估算。
- `explorer`（hints/candidates）、`value_assess`、`dedup_judge`、`research_plan` 等选题与检索 Context **零画像字段**（代码硬断言：非 `zpd` 阶段的落盘 Context JSON 中若含 `"profile_summary"` 立即抛错终止）；`zpd_context` 只注入聚合信号（学科画像均值/置信度/`guessing_ratio`/`unreadable_ratio` 等），不注入原始作答记录。

### 22.5 Researcher 检索、核验与预算分层（`research/`）

- **检索源顺序与实测**：默认 `OpenAlexSearchProvider` 在前、`CrossrefSearchProvider` 兜底（前者 `RetryableError` 时自动 failover）。真实网络实测 Crossref `/works` 返回 HTTP **429**、OpenAlex `/works` 返回 **200**，故 OpenAlex 优先能显著减少无谓 429 退避。
- **通用搜索预留与最终兜底（Phase 5 新增）**：`research/search.py::build_search_providers` 构建检索链 **OpenAlex → Crossref → Tavily（可选通用搜索）→ DeepSeek 付费搜索（最终通用搜索兜底）**：
  - `TavilySearchProvider`：已实现真实 HTTP 调用（`POST https://api.tavily.com/search`，Bearer `TAVILY_API_KEY`）；`research.web_search_provider` 现默认 `"tavily"`、`tavily_search_depth` 默认 `"basic"`（免费额度 rpm 100 / 月 1000，`basic` 更省额度）；`TAVILY_API_KEY` 缺失时自动跳过不报错，用于覆盖 OpenAlex/Crossref 未收录的工程/科普/行业领域。2026-12-24 真实调用 1 次 `basic` 搜索（`max_results=3`）验证通过，返回 3 条并解析为 `search_provider="tavily"`；未用 Tavily 跑完整 Dry Run 以节省额度。
  - `DeepSeekSearchProvider`：最终通用搜索兜底，默认关闭（`research.deepseek_search_enabled: false`）；配置 `deepseek_search_endpoint_url`、`deepseek_search_model` 与 `deepseek_search_api_key_env`（默认 `LLM_API_KEY`）后追加在检索链最后。**2026-12-24 可行性探测结论**：当前 DeepSeek 中转 `/v1/models` 仅暴露 `deepseek-v4.1-flash`/`deepseek-v4-pro`；`POST /v1/search` 返回 404 `Invalid URL`（无独立搜索端点）；`POST /v1/responses` 带 `tools:[{"type":"web_search"}]` 返回 200 但无 `web_search_call` 输出且 `annotations=[]`（未真实执行搜索）。因此当前中转不提供可用内置/付费搜索，保持配置占位与 Provider 接口（HTTP 契约见类 docstring），待有可用端点时按实际端点配置。
  - 缺失可选 Key/端点时只是不加入该 Provider，不会导致整条检索失败。
- **核验**：DOI 经 OpenAlex 标题核验、Crossref DOI 兜底（标题相似度 ≥0.35 判 `verified_doi`），未通过 DOI 核验的候选仍需网页可达；SSRF 防护拦截内网 IP、`localhost`、非 http(s)、userinfo URL；`seed_url` 占位标题会被真实网页 `<title>` 替换。
- **单轮 vs 运行级预算分离**：`research.max_search_queries=8`（单轮查询上限）与 `max_pages_to_fetch=15`（单轮抓页上限）只约束单次 `collect`；运行级 `BudgetLedger` 使用 `max_run_search_queries=24`、`max_run_pages_fetched=45` 作为整个 Run（含顺位重规划）累计硬顶。抓页配额在基础来源与证据来源之间公平分配（至少为基础来源保留 `min_foundational_sources`、为证据来源预留约 1/3 页面槽位），避免真实检索中基础来源结果充足时饿死证据来源；`sufficient` 需同时满足 `min_verified_sources`、`min_foundational_sources` 与 `min_evidence_sources`（默认 1）。每次 `collect` 按剩余运行预算切片 `queries` 与 `to_verify`，预算耗尽时返回 `sufficient=False` 而不抛穿账本。材料不足时顺位选取下一个 `rank_eligible_candidates` 未尝试候选（计入 `replan_count ≤ max_replan`），不调 `research_synthesize`。

### 22.6 `DailyPipeline`（`core/pipeline.py`）有限编排与 Phase 4 边界

- **10 个阶段**：`explore → candidates → score → dedup → zpd → select_plan → research → write_review → knowledge_update → publish`（`DAILY_STAGE_NAMES`）。普通字段更新（`replan_count`、`revision_count`、`selected_*`、`budget`）用 `_patch_fields` 直写 `state.json`，避免非法的同状态转换（`RUNNING→RUNNING`）。
- **判重/来源重规划**：判重全排除且 `replan_count < max_replan` 时重生成 1 次（`allow_supplement=False`）并补做 `value_assess`+打分+判重；仍全排除则 FAILED。
- **Write-Review 闭环**：先跑 `check_draft_hard_gates`——失败则纯代码合成 `verdict="revise"` 报告（**不调 Reviewer LLM**）；硬门禁过才调 Reviewer。修订轮数 `< review.max_revision_rounds`（默认 24）时，先判断是否需要紧凑重校准：`selection_plan.json` 未置 `plan_evidence_calibrated`，或最新内容审查中存在 critical/major（排除纯 `code_hard_gate`），或 minor 明确指向计划/教学规格冲突，则用独立 `PlanAmendment` 更新 LearningPlan+TeachingSpec 并持久化；否则沿用已校准版本。再 `writer.revise`，超轮抛 `_PipelineAbort` 并按 `review.on_exhausted` 置 `FAILED`（`abort`）或 `AWAITING_APPROVAL`（`awaiting_approval`）。`DraftArticle` 的可选 `revised_learning_plan` / `revised_teaching_spec` 允许 Writer 随修订一次性替换研究前生成的计划与教学规格；代码验证后覆盖 `selection_plan.json`，Reviewer、硬门禁与后续成文都读取新版本。用 `--from-stage write_review` 续跑时，若已有 `draft_current.json` + `review_report.json` 且修订未耗尽，直接从保存的草稿与最新审查继续 `writer.revise`，不重跑初稿。Revision 指令要求外科手术式修订：只改审查问题及连带不一致处，保留未受影响原文与已通过的 TeachingSpec 例子/锚点/要点；把证据不足的断言改成证据允许的具体表述并同步修正标题/核心论点/摘要/学习目标/题组/解析，禁止整体压缩成空泛版本或只在文末加免责声明。
- **Phase 4/5 发布边界**：`knowledge_update` 只在**内存**中应用 KnowledgeDelta，把 `staged_article.json`、`staged_concepts.json`、`staged_theories.json`、`staged_keywords.json`、`delta_archive.json` 写入私有 `runtime/runs/<run_id>/artifacts/`。Phase 5 起：Dry Run 在 `publish` 阶段渲染私有预览 `runtime/runs/<run_id>/dry_run_preview/site/`、写 `publish_deferred.json` 并保持 `publish=SKIPPED`（公开零写入、`outcome.published=False`）；非 Dry Run 在 `publish` 阶段执行门禁 + 公开 5 目录原子发布，`publish=COMPLETED` 且 `outcome.published=True`（详见 §23）。
- **零公开写入与 Dry Run**：向量索引在系统临时目录 `ce_p4_staging_*` 建 staging `EmbeddingIndex`（仅当公开 `data/embeddings` manifest 的 model+dim 与当前 embedder 完全一致时复制缓存，退出时关闭连接并删除目录）；公开 `data/`、知识库与正式 `domain_profiles.json` **零写入**（测试做逐文件哈希字节级验证）。非 dry 新运行若目标日期已存在于公开 `published_dates()`，直接以 `SKIPPED`（`skipped_reason="already_published_for_date"`）结束且 0 LLM 调用。
- **无反馈暂停（成本守卫）**：非 dry 新运行在开工前检查私有 `feedback/surveys/*.json` 与 `feedback/records/*.json` 的最近 `received_at`（按站点时区）；若距目标日期已连续 `feedback.pause_after_idle_days`（默认 7）天没有任何反馈，直接以 `SKIPPED`（`skipped_reason="feedback_idle_pause:last=<日期>"`）结束且 0 LLM 调用。站点主提交任意反馈后下一次运行自动恢复；从未有过反馈时不暂停（冷启动）；Dry-run 与 resume 不受影响；设为 null 可关闭。
- **断点恢复**：`pipe.resume(run_id, from_stage=...)` 继承 `state.json` 中的累计 `BudgetLedger`（重启不能刷预算）；恢复点之前的已完成阶段保持 `attempts` 不重新执行；`RUNNING`/`AWAITING_APPROVAL` 先合法转 `FAILED` 再 `PENDING`；终态 `COMPLETED`/`SKIPPED` 拒绝 `from_stage` 重置（抛 `StateTransitionError`）。失败摘要经 `_redact` 脱敏密钥。

### 22.7 Phase 4 测试与真实 API 实测记录

- 离线测试：`tests/test_workflow_agents.py`（13 项 Agent/Context/检索核验/门禁/Updater 规则）+ `tests/test_pipeline_phase4.py`（10 项端到端 Mock DAG 场景，含硬门禁+两轮修订通过、超轮 abort/awaiting_approval、判重重规划成败、研究不足顺位重规划不调 synthesize、极端相反画像与 `in_zpd=False` 不改变选题标题与探索分但改变 `TeachingSpec`、总调用/Token 预算硬顶不超限、阶段/角色路由与独立 Key、FatalError 失败后恢复继承账本与终态保护）。
- **全量测试实测**：**109 passed**（含 Phase 0~3 回归与 `-W error::ResourceWarning` 零未关闭句柄告警），`ruff check` 全绿，总覆盖率 **91%**；导出 JSON Schema 由 22 个增至 **31 个**（新增 9 个工作流 Schema）。
- **真实 API 实测（经用户授权“这俩模型都不贵随便测”）**：
  - DeepSeek 中转（model `deepseek-v4.1-flash`）：支持 `json_schema`；`ExplorerAgent.generate_candidates`（3 候选）真实冒烟一次成功：**1 次 LLM 调用、5,371 Token、耗时 26.40s**，返回 3 个合法候选（astronomy_space frontier、earth_environment+life_sciences interdisciplinary、chemistry deepening）。
  - Qwen Embedding（`qwen3.7-text-embedding`）：模型默认返回 1024 维（Phase 4 曾按默认值修正为 1024）；Phase 5 收尾经用户确认改为显式 **2560** 维（`embedding.dim: 2560`、`embedding.send_dimensions: true`，`.env` 同步 `EMBEDDING_DIM=2560`/`EMBEDDING_SEND_DIMENSIONS=true`，权限保持 `0o600`），真实调用验证返回 2560 维且 L2 范数 1.0。Provider 与 FAISS+SQLite 检索链路验证正常（自检索 L2 距离 ≈ 1.0 余弦内积）；切换维度后旧索引因 manifest 指纹不匹配需重建（当前公开 `data/embeddings/` 为空）。
  - 未打印任何 API Key，异常信息均做脱敏处理；远端公开/私有仓库仍未创建（按原计划留待 Phase 6）。本地私有目录 `/Users/page/Documents/GitHub/cognitive-evolution-engine-state` 已建目录结构、空画像并完成本地 `git init` + 初始 commit（`e898e30`，无 remote、未 push）。

---

## 23. Phase 5 已落地的静态网站与发布模块索引（代码为准）

### 23.1 页面、模板与本地前端资源

- **模板**（`templates/`）：`base.html`（语义化布局、skip link、viewport、本地 KaTeX/CSS/JS 引用）、`_macros.html`（文章卡片、覆盖条、客观题 `fieldset`、来源条目）、`index.html`（首页：系统介绍、最新文章主卡片、最近 6 篇卡片、长期学科覆盖概览条）、`articles_index.html`（文章列表：按年分组、原生 JS 关键词/学科筛选，无 JS 可读）、`article.html`（文章详情：标题/日期/学科标签/摘要/正文/阅读目标/核心概念/分基础与证据两组参考资料/客观检验题区/反馈导出/上一篇下一篇）、`disciplines_index.html`（学科总览）、`discipline.html`（学科详情：长期/近期等效篇数占比、目标占比、相关文章、跨学科关联、二级基础标签；缓冲区为开放标签池并列出待审新标签）、`knowledge.html`（概念/理论/关键词索引）、`about.html`、`404.html`。
- **客观题与反馈交互（零网络请求）**：每题 `<fieldset class="quiz-item" data-question-id="qN">`，单选 `radio` / 多选 `checkbox`（按 `options` 顺序标 A/B/C/D/E），四态把握度互斥 `radio`（默认 `sure`：`sure`/`guessing`/`unknown_unreadable`/`unknown_unsolvable`），切到 `unknown_*` 时自动清空并禁用选项；折叠 `<details class="answer-analysis">` 展示正确答案、逐项 `note`、干扰项 `misconception` 与整题 `explanation`；“下载反馈 JSON”/“复制反馈 JSON” 纯本地 `Blob` + 剪贴板（带 `textarea` 降级），导出结构严格符合 `FeedbackSubmission`（`format_version: 1`, `article_id`, `exported_at`, `responses[{question_id, confidence_state, selected_option_ids}]`），无任何 `fetch(`/`XMLHttpRequest`（测试静态断言）。
- **样式**（`static/css/style.css`）：书籍式阅读排版（内容栏 `--content-width: 44rem`、`line-height: 1.8`、中文衬线/黑体系统字体栈、暖纸浅色 + `prefers-color-scheme: dark` 深色）、移动端 `@media (max-width: 640px)` 流式布局、触控热区 ≥44px、代码/表格横向滚动、`focus-visible` 与 `prefers-reduced-motion`。
- **公式**：`static/vendor/katex/` 本地 vendor **KaTeX 0.19.1**（`katex.min.css`、`katex.min.js`、`contrib/auto-render.min.js`、全套 `fonts/` 与 MIT `LICENSE`，共 64 文件约 1.38MB，离线可用）；Markdown 经 `pymdownx.arithmatex`（`generic: true`）输出 `\(...\)`/`\[...\]` 由本地 auto-render 渲染。

### 23.2 发布模块（`publishing/`）

| 模块 | 职责 |
|---|---|
| `markdown_render.py` | `[^src_...]` 引用转为 `<sup class="cite"><a href="#source-src_...">[n]</a></sup>`；`markdown`（`extra/toc/sane_lists`）+ `arithmatex`；`nh3` 白名单消毒（禁 script/事件属性/javascript:，外链加 `rel="noopener noreferrer"`） |
| `renderer.py` | `SiteRenderer.render(public_data_dir, output_dir)`：加载公开文章/概念/理论/关键词，`compute_coverage` 统计，渲染首页/文章列表/每篇文章/14 个门类详情（缓冲区额外列待审新标签）/知识索引/关于/404，复制 `static/`，执行内部链接检查；输出 `SiteBuildResult` |
| `linkcheck.py` | 纯本地 HTML 解析检查全站内部 `href`/`src` 与 `#fragment`，支持 `site.base_path`，返回断链列表 / `assert_no_broken_links` |
| `privacy_scan.py` | 扫描公开树文本文件是否含已注册密钥值、私有状态路径或 token 形态（`sk-`/`ghp_`/`github_pat_`/`tvly-`） |
| `atomic.py` | `AtomicPublisher`：公开 5 目录（`data/articles`、`data/knowledge`、`data/exploration`、`data/embeddings`、`site`）两步 rename（`official→.backup/<run_id>`、`.staging/<run_id>→official`）+ `journal.jsonl`（O_APPEND+fsync）+ manifest `committing/completed/rolled_back` + 失败逆序回滚 + `recover_if_needed()` 启动恢复；锁文件 `<repo>/.publish.lock` |
| `publication.py` | 发布门禁 `validate_public_data_gates`（Schema/受控学科/权重和 1/长度 2200~12000/无模板占位/引用白名单/来源核验/客观题结构与维度覆盖/概念·理论·关键词双向引用一致）；`build_staging_publication` 在 `.staging/<run_id>/` 合并 staged 文章与知识库、重建 `exploration` 状态、同步 staging 向量索引（Embedding 网络调用在拿锁前完成）、渲染 staging `site/`、运行 linkcheck/首页最新文章/隐私扫描门禁；`publish_run` 原子提交；`build_dry_run_preview` 仅在私有 `runtime/runs/<run_id>/dry_run_preview/` 构建预览（公开零写入） |
| `server.py` | `make_server(site_dir, host="127.0.0.1", port=...)`：`ThreadingHTTPServer` + 只读 Handler（仅 GET/HEAD；POST/PUT/DELETE/PATCH 返回 405；拒绝非 `127.0.0.1` 绑定） |

### 23.3 CLI、离线 Mock、初始公开数据与本地验证

- **CLI（`cli.py`）**：
  - `run`：默认 `--dry-run` 纯离线 Mock（`providers/offline.py::OfflineMockRouter` + `HashingMockEmbedding` + 离线搜索/HTTP，零外部调用），输出私有预览；`--dry-run --live-llm` 使用真实配置的 LLM/Embedding/检索但隔离输出；`--no-dry-run` 真实运行并原子发布。输出 JSON 摘要（不含私有绝对路径，仅给相对 `preview_site_relpath`），经 `PrivacyGuard` 脱敏。
  - `build-site`：校验公开数据门禁后从公开 `data/` 渲染站点到 `--output-dir`（默认 `site/`）。
  - `serve`：在 `127.0.0.1` 提供只读静态站点（默认 `--port 8000`）。
  - `feedback submit --file` / `feedback list` / `feedback review --article-id`：复用 Phase 3 判分/权重/预生成讲解/私有存储模块，提交反馈并输出客观判分与预生成解析（幂等）。
- **离线 Mock 复用**：Phase 4 测试辅助中的 Mock 构造与离线检索/HTTP 已抽到 `providers/offline.py`（`tests/workflow_helpers.py` 薄重导出），CLI 默认离线 Dry Run 与测试共用同一实现。
- **初始公开数据**：`data/` 已落盘合法空 JSON（`articles/index.json`、`knowledge/{concepts,theories,keywords}.json`、`exploration/{state,candidates}.json`，`data/embeddings/` 空目录 `.gitkeep`），空数据可直接 `build-site` 生成空站点且无断链。
- **本地验证脚本**：`scripts/verify_local_site.py` 起临时端口只读服务器，检查 5 类页面 + 本地 KaTeX/CSS/JS 资源 HTTP 200、文章页含 `quiz-root`、全站零断链。

### 23.4 测试与质量现状（Phase 5 收尾实测）

- 新增 `tests/test_site_phase5.py`（7 项）：Markdown/公式/引用/消毒、5 类页面 + 客观题 DOM + 移动端/阅读体验 CSS 不变量 + JS 零网络、空数据构建、linkcheck/隐私扫描检出、原子发布成功/回滚/崩溃恢复、CLI 离线 Dry Run 预览 + `build-site` + 本地只读服务器（GET 200 / POST 405）、`feedback submit/list/review` 幂等。
- 全量测试：**124 passed**（含 Phase 0~4 回归与 `-W error::ResourceWarning` 零未关闭句柄告警），`ruff check` 全绿，总覆盖率 **90%**；JSON Schema 仍为 **31 个**（`settings.schema.json` 已同步新增字段：`llm.fallback_to_default`、`embedding.send_dimensions`、`research.tavily_search_depth`、`research.deepseek_search_*`、`research.min_evidence_sources`、`research.max_run_*`）。
- **Qwen Embedding 维度实测**：通过真实接口显式传 `dimensions` 实测 `1536 / 2048 / 2560` 均返回对应维度（模型默认 1024）；新增 `embedding.send_dimensions` 透传 `dimensions: dim`。**最终配置采用 2560 维**（`settings.yaml` `dim: 2560` + `send_dimensions: true`，`.env` 同步；2026-12-24 真实调用验证返回 2560 维、L2 范数 1.0）；切换维度需重建向量索引（manifest 指纹会阻止混用，当前 `data/embeddings/` 为空无影响）。
- **真实接口 Dry Run 预实测（`cognitive-engine run --dry-run --live-llm --target-date 2026-12-24`）**：**成功完成**（run_id `20261224T085311Z-9fcc1c`，耗时约 23 分 09 秒）：
  - 结果：`status=completed`、`dry_run=true`、`published=false`、`publish=skipped`；**18 次 LLM 调用、242,209 Token**（≤ 400,000 硬顶）、8 次搜索查询、15 次页面抓取、`revision_count=1`、`replan_count=0`；各阶段调用均未超 `default_per_stage_limits()`。
  - 成品文章：`20261224-high-dimension-concentration-random-matrices`《测度集中与随机矩阵普适性：高维几何为何让距离直觉失效，并界定推断的相变边界》，正文 **5,169 字**、**6 道客观题**（concept/mechanism/transfer 全覆盖）、**12 个已核验来源（7 基础 + 5 证据）**、正文 12 处 `[^src_...]` 引用、8 个概念、最终审稿 `pass`（1 轮修订后）。
  - 隔离验证：公开仓 `data/` 10 个文件 SHA256 全部不变，未生成 `site/`、`.staging/`、`.backup/`、`.publish.lock`；正式 `feedback/domain_profiles.json` 未改动；所有非 `zpd` Context 均不含 `profile_summary`；预览站点渲染在私有 `runtime/runs/<run_id>/dry_run_preview/site/`（109 个文件、19 个页面），经 `scripts/verify_local_site.py` 本地只读服务器验证 5 类页面 + 文章详情 + 本地 KaTeX/CSS/JS 均 HTTP 200 且全站零断链。
  - **预实测发现并修复的真实模型兼容问题**（均已补回归测试）：
    1. `cli.py::_repo_root()` 曾误用 `parents[3]`（应 `parents[2]`），导致默认公开仓根解析为仓库父目录、私有目录被误判在公开仓内；已修正并加回归断言。
    2. 真实模型为 `ExplorationHints` 多输出 `candidates` 字段：Prompt 拆清子任务 A/B 顶层字段；Provider 仅在**全部校验错误均为 `extra_forbidden`** 时递归剥离未声明字段后重校验（不掩盖缺字段/类型错误）。
    3. `ResearchDossier` 的 `list[str]` 字段被模型返回为对象数组：Prompt 明确字符串数组 + `field_validator` 将对象/标量项安全拼接为字符串。
    4. 真实检索单查询返回较多结果时基础来源占满 15 个抓页槽位、证据来源被饿死：抓页配额改为按类别公平分配（证据约 1/3 槽位），并新增 `min_evidence_sources=1` 纳入 `sufficient` 判定。
    5. 推理模型 `deepseek-v4.1-flash` 的思考 token 计入 `max_tokens`，8192 时 `finish_reason=length` 且 `content` 为空（writer 必然失败）：`llm.max_output_tokens` 默认 YAML 提升为 32768；Provider 对 `finish_reason=length` 的截断 JSON 快速抛明确 `FatalError`（不再做无意义格式重试）。
    6. 真实模型在 JSON 字符串内输出裸换行/控制字符：Provider 改用 `json.loads(..., strict=False)` 宽容解析（仍严格校验 Schema）。
    7. `explorer_hints` 与 `research_synthesize` 阶段硬顶由 2 提升为 3（11 键总和 29 < 30），为 Provider 内部修复与 Agent 外层契约重试留余量。
    8. Phase 6 托管真实 Dry Run 暴露真实模型结构化输出随机失败后：`reviewer` 3→4、`research_synthesize` 3→4、`explorer_hints` 3→2，11 键总和仍为 30；`SourcedPoint.text` 作为 `statement` 同义键映射，`ResearchDossier` 超额列表仅裁剪尾部，必填、长度、来源白名单与 post-validator 不放松。四次托管验收的最终成功记录见 [`docs/phase6-delivery.md`](phase6-delivery.md) §4。

### 23.5 Phase 5 收尾实测与 Phase 6 移交（2026-12-24）

- **配置收尾**：Embedding 切换为显式 **2560 维**（真实调用 1 次验证通过）；`research.web_search_provider` 设为 `"tavily"`（`tavily_search_depth: "basic"`），真实调用 1 次 `search`（`max_results=3`）验证解析正常，未跑完整 Tavily Dry Run 以节省免费额度（rpm 100 / 月 1000）。
- **DeepSeek 搜索可行性探测**（极少量请求）：中转仅 `deepseek-v4.1-flash`/`deepseek-v4-pro`；`POST /v1/search` 404；`POST /v1/responses` 的 `web_search` 工具返回 200 但无 `web_search_call`/`annotations`，未真实执行搜索；保持 `deepseek_search_enabled: false` 占位。
- **Pages 仓只读探测**：`Hisou-Tenshi/Hisou-Tenshi.github.io` 已存在且非空（现有个人主页，`main` 分支根目录 legacy Pages 构建，`CNAME=hisoutenshi.uk`，HTTPS 强制，含 `data.yml` 每小时刷新与 `purge-cache.yml` 每次 push 校验 `stamp-assets.mjs --check`）；根目录部署会覆盖现有主页，跨仓库发布只能走子路径或独立项目仓。
- **移交文档**：详见 [`docs/phase6-handover.md`](phase6-handover.md)（方案 A：`Hisou-Tenshi.github.io` 子路径 `/cee/`，推荐；方案 B：独立 Pages 仓；Actions 草案、Secrets 名称清单、Phase 6 代码改造点与待用户决策事项）。
- **仍待 Phase 6 授权**：远端公开/私有仓库创建与推送、Pages 子路径发布代码改造与同步脚本、Secrets 配置、Actions workflow 创建（默认 `workflow_dispatch` 且 `dry_run=true`，`schedule` 停用）、是否用 Tavily 跑完整 Dry Run。

---

## 24. 学科分类 v2 补丁（14 个一级门类 + 兜底缓冲区，2026-12-24 建立，2026-12-26 收紧规则）

- **背景**：原 12 门类 / 77 小类严重偏科；用户提供 13 个正式门类及各自的粗粒度、可复用二级基础标签，并要求第 14 个「缓冲区与新兴」作为未归类新标签的唯一存放地。2026-12-26 起缓冲区改为 `target_share: 0.0`、前 13 个正式门类均分配重（各 1/13）；固定标签现共 113 个，缓冲区 `subdisciplines: []`、`accepts_unlisted_tags: true`。
- **受控边界**：`Discipline.subdisciplines` 对正式门类必须非空；Schema 仅允许 `accepts_unlisted_tags: true` 的门类留空。`Taxonomy.validate_tags` 对未知二级标签要求格式 `^[a-z][a-z0-9_]{1,79}$` 且所选 `discipline_ids` 含开放缓冲区；固定标签仍强校验父门类归属，缓冲区的已知固定标签也按正常父类校验。缓冲区新标签不自动进入固定词表，校验代码不自动改写历史文章或私有画像；旧分类数据只在明确的一次性迁移中改写。
- **选题与上下文**：`core/context.py` 的 `discipline_coverage` 每项新增 `accepts_unlisted_tags`；`config/prompts/explorer.md` 说明优先使用已有合适标签，只有缓冲区的 `subdiscipline_ids` 可含新标签；离线 Mock 与新门类对齐。
- **渲染与前端**：`publishing/renderer.py` 用 YAML 中的名称与描述、文章中的实际二级标签动态生成覆盖和详情；缓冲区列出待审新标签（ID、篇数、说明），正式门类仅列固定标签。`templates/_macros.html`、`disciplines_index.html`、`discipline.html`、`index.html` 与 `static/css/style.css` 支持新布局；不硬编码旧 12/77 名称与数量。新文章与 14 门类展示、缓冲区开放标签均有单测覆盖。
- **Schema 与迁移**：`schemas/disciplines.schema.json` 增加 `accepts_unlisted_tags`。升级后发现线上并非空数据，因此对既有验收样题做了显式一次性迁移：一级门类 `computer_information → engineering_technology_information`、`mathematics → math_natural_sciences`；二级标签 `computer_architecture_systems → computer_information`（归入工程与信息技术）、`mathematical_logic → mathematics`（归入数学与自然科学）。样题 article/index/concepts/topic.primary_discipline_id 与 exploration/state.json、私有 `feedback/domain_profiles.json`、`feedback/records/fb_26658def4f6816c1.json` 均已迁移；文章权重保持 0.7/0.3，画像分数不变，历史反馈权重仍为 0.56/0.24。旧验收样题不是正式管线产物，仍独立存于 Pages 验收路径；未触发付费运行或正式发布。
- **验证**：`.venv/bin/python -m pytest -q` **151 passed**；`.venv/bin/ruff check src tests` 全绿。新增/更新覆盖：taxonomy 缓冲区边界与权重守恒、site 动态 14 门类和待审新标签页面、pipeline 与 CLI/feedback 测试对新 ID 的回归。迁移后 Pages build `c433ab6` 与 purge 均成功；线上首页显示 14 门类覆盖与 1 篇样题，新工程门类详情 200、旧 `/disciplines/physics/` 404，缓存已刷新。

---

## 25. 反馈与学习上下文的第二补丁（2026-12-24）

- **真实个人背景 → 私有学习上下文**：人工整理的 `profile/learner_profile.json` 留作私有仓 provenance；`scripts/derive_learner_context.py` 白名单派生小型 `profile/learner_context.json`（`LearnerContext`，导出 `schemas/learner_context.schema.json`），保留规范化的学习偏好短指令、与当前学科相关的先修假设/兴趣锚点、语言与两轴难度 EWMA。原件、证据列表、低置信度猜测不直入模型；主题选择/判重永不读取它。
- **难度刻度**：每篇文章开头有两道 1..5 级互斥自评（知识点难度、语言难度），与客观题分数分离；仅当两轴齐全时进入 `FeedbackSubmission.difficulty_ratings`，并写入 `FeedbackRecord` 与私有学习上下文。overall EWMA `step=0.35`，按文章学科覆盖权重分账的 per-discipline step 为 `0.35×clamp(weight,0.25,1.0)`；缺样本回退 overall，样本不足不做硬性难度约束，不改变 DomainProfile 的掌握度。
- **作答体验**：选项在每次页面加载时由浏览器 Fisher-Yates 随机重排，同步更新字母、正确项标注与解析排序（稳定 `option_id` 不变）；题种默认混合概率且题量 ≥4 时保证每篇同时有单选与多选（显式概率 0/1 例外）。答案与解析初始隐藏，只有点击“查看结果与解析（仅本页）”后由纯前端本地判卷并全部揭示；“完全不会/未作答”不计分，“拿不准”只供本页对照。任何身份都可用本地判卷，不请求 API、不写入仓库；改答案立即隐藏结果。CLI/社区提交另有身份或权限边界。
- **品牌与独立设计**：Horizons 继续使用从零设计的纸墨/朱砂观测台年鉴样式（不复用个人主页或旧模板）。页眉用主站同款鸟居/「全人類の緋想天」与 Horizons 标识组合并以竖线分隔；页脚融入主站署名、格言与版权延续信息；新增单色 SVG favicon；首页图版 01 全站复用同一内联图版，无逐次重绘与落盘。
- **验证**：后端新增 6 个学习上下文/刻度测试（规范化白名单、旧记录兼容、完整自评入库、EWMA、部分自评拒绝、过期私有路径拒绝）并在前端断言/题种保证/QA 验证中覆盖；当前全量 **157 passed**、`ruff check .` 全绿、浏览器本地 12 次刷新确认选项顺序变化、10 个 rating input、空白不揭示、正确/错选反馈、修改自动隐藏、payload only-complete、无 JS 异常（最终截图与静态资源 hash 以本轮部署为准）。

## 26. 模型稳定性、结构化兼容与预算余量（2026-12-25）

- **两类失败分开处理**：主模型/中转 HTTP 瞬时错误在 `OpenAICompatibleLLMProvider` 内指数退避（`LLM_MAX_RETRIES`，默认 2 次；基础延迟 1s、封顶 20s、±10% 抖动，`Retry-After` 作为下限并受封顶约束），覆盖 408/409/425/429 与 5xx 及网络/超时；重试耗尽或 401/403/404 等非瞬时错误进入 Agent 层一次基础 `llm` 回退。HTTP 200 但响应是拒答（`message.refusal`、`content_filter` 或短自然语言拒绝文本、`finish_reason=reasoning_only`）立即抛 `ModelRefusalError`；**拒绝文本绝不做格式修复、不重试、不落盘原文**，直接回退。Agent 层不再叠加 `run_with_retries`，瞬时错误请求数严格有界。
- **长上下文读超时与断点续跑**：单次 LLM HTTP 读超时默认 300 秒（原 120 秒），可用 `LLM_TIMEOUT_SECONDS` 或同名 GitHub secret 覆盖；真实生产 run `51711288744` 在 `write_review` 的修订调用上主模型与基础回退模型均于 120 秒读超时（修订 payload 约 71KB）。`daily-run.yml` 的 `workflow_dispatch` 支持可选 `resume_run_id` / `from_stage`，传入后 CLI 使用 `--resume` / `--from-stage` 从私有状态仓恢复并跳过已完成阶段（`repository_dispatch` 不传这两个参数，仍为全新运行）。
- **内容审核超轮与修订收敛（当时版本；现行见下一条）**：断点续跑 run `51715872816` 在 300 秒超时下完成 19 次调用（274,853 Token），未再发生网络/预算失败，但两轮修订后仍未通过严格的 Reviewer 内容门禁（`review_revision_rounds_exhausted`）。保持质量门槛不降，当时将 `review.max_revision_rounds` 从 2 提至 **4**；`INSTRUCTION_REVISE` 要求对证据不足或把假说写成定论的断言必须删除或降格为假说，并同步修正标题、核心论点、摘要、学习目标、解题答案/选项/解析与总结，禁止只在文末加免责声明；不得新增没有 allowed_sources 摘录直接支撑的机制或预测。
- **真实平铺评分规范化**：`CandidateValueAssessment` 接受模型实际常返回的平铺 `knowledge_value/interdisciplinary_value/novelty_value/reasons`，规范化为 `scores` 嵌套对象，落盘形态不变；prompt 同步明确嵌套结构。
- **未转义引号窄修复**：完成严格 `json.loads` 失败后，仅对字符串值内未转义 ASCII 双引号做受控转义再解析；不放松 Pydantic 校验和枚举约束。
- **预算余量**：全局调用 84（原 72）、Token 1200000（原 900000）；11 个阶段硬顶总和 81（explorer_hints 4 / explorer_candidates 8 / value_assess 6 / dedup_judge 6 / zpd 3 / learning_plan 10 / research_plan 4 / research_synthesize 8 / writer 14 / reviewer 14 / knowledge_updater 4）。预算仍是硬顶，`BudgetExceededError` 永不回退。
- **研究后计划修正与修订续跑（第三轮补丁）**：生产 run `20261225T024250Z-5ad2ab` 经 300 秒超时与两轮续跑后仍以 `review_revision_rounds_exhausted` 失败。根因是 `LearningPlan` 与 `TeachingSpec` 在检索前生成，`DraftArticle` 无法更新它们，Reviewer 一直用旧的、超出证据的论点审稿，Writer 只能反复改正文。现在 `DraftArticle` 新增可选 `revised_learning_plan` / `revised_teaching_spec`；Writer 可提交完整修正案，代码写回 `selection_plan.json` 并让硬门禁、Reviewer、成文和知识更新都用修正后的版本；修订指令同时要求重新写一个证据所能承担的论点，不得只保留旧标题或只加限定词。`review.max_revision_rounds` 当时为 8（现为 12，上限 12）；`write_review` 断点恢复时若已有 `draft_current.json` + `review_report.json` 且轮次未耗尽，直接对保存的草稿执行 `writer.revise`，不再从初稿重来。实际生产续跑 run `51725077846` 暴露了可选修正案的致命不足：模型返回的 `revised_learning_plan`/`revised_teaching_spec` 均为 `null`，旧论点仍在 `selection_plan.json`，Reviewer 连续 6 轮以旧计划审稿。现在新增 `PlanAmendment`（仅 `learning_plan` + `teaching_spec`）与 `WriterAgent.recalibrate_plan`：当需要修订且计划尚未校准（`plan_evidence_calibrated` 未置位）时，在修订前强制调用一次紧凑重校准，以工作写手模型与 `learning_plan` 预算阶段记账；结果覆盖并持久化到 `selection_plan.json`，再以新计划/规格调用 `writer.revise`，之后所有 Reviewer/硬门禁使用新版本。可选随稿修正案仍保留；任一修正案写入也会置 `plan_evidence_calibrated`。Writer/Reviewer 阶段硬顶相应为 14/14，全局调用 84、Token 1200000。
- **验收**：全量离线 **182 passed**、`ruff check .` 全绿；隔离重放生产失败输入后，主模型首次即返回嵌套合法评分（1 次调用 / 8345 Token，不再需要回退），确认是结构契约而非选题内容导致失败。托管生产 run 51709181699 原报 `BudgetExceededError: Stage 'value_assess' LLM call ceiling (2) reached`，根因与修复如 §26 上述；提高修订上限与强化修订指令后再次全量回归仍为 182 passed。第三轮计划修正补丁此前新增 2 个回归测试（修正案传到 Reviewer/持久化、write_review 从保存草稿续跑）；本轮强制计划重校准补丁新增 2 个回归测试：Writer 两字段为 null 时，独立紧凑 PlanAmendment 在修订前替换并持久化计划与教学规格，发送给下一版稿与 Reviewer，且重校准单独计入 learning_plan；PlanAmendment 对模型超限返回的三类教学建议列表按上限裁剪（先修 12 / 直觉锚点 8 / 误区 5）并截短 bridge_hint 至 300 字，标量仍严格校验。生产续跑 run 51727314505 暴露重校准模型返回超过 5 条 `misconceptions_to_preempt`，主/备模型各自 Schema 修复重试后仍未通过并耗尽旧 learning_plan 上限 6；现已将该阶段上限提至 10（有修复/回退余量）。全量 182 passed、ruff 全绿，导出 33 个 Schema。


## 27. 修订收敛与门禁余量（2026-12-25 第四轮补丁）

真实生产续跑 `51728137317` 从 `write_review` 恢复，强制 `PlanAmendment` 重校准成功并把校准后的计划/教学规格持久化到 `selection_plan.json`；随后 Reviewer 不再按旧计划挑错，但仍连续要求内容修订。到第 8 轮，Writer 每次被要求“完整重写”后反复删减内容：初稿有一千多字的完整机制段落，后续 draft 缩到约 2930 字，新报告同时出现“少了蓝天散射锚点、少了月光罗盘候选解释、q4 注释仍把 CO₂ 处理当成补能直接检验”等因重写产生的回归；说明只加轮数而不改修订策略会振荡消耗预算。保持 Reviewer 的质量门禁不降，本轮调整：

- `review.max_revision_rounds`：8 → **12**（schema 上限 12）；Writer/Reviewer 阶段硬顶 14 → **18/18**，全局预算 84/1,200,000 → **100 次 / 2,400,000 Token**；阶段硬顶总和 89，`BudgetExceededError` 仍是硬停，不回退、不重置。
- `INSTRUCTION_REVISE`：从“对全部问题完整重写”改为**外科手术式最小充分修订**。只改审查问题及连带不一致处，保留未受影响段的原文、教学规格要求的例子/直觉锚点/术语解释与已通过要点；禁止整体压缩、换一种更保守笼统的写法、用免责声明代替正文修正。修订后两遍自检：逐条对应 issues，并核对正文/题面/选项/答案/注释/解析一致性及全部学习目标覆盖。
- `PlanAmendment` 对模型超限的三类教学建议列表按上限裁剪并截短过长 `bridge_hint` 的规范化保留；它只处理无害的列表超长，标量类型与交叉约束仍严格，校准内容仍由 Reviewer 逐项检查。
- 续跑 `--resume --from-stage write_review` 保存并恢复上一轮草稿、最新审查、校准状态与预算台账，不重跑已成功的检索/初稿阶段。

**验收**：全量离线 **182 passed**、`ruff check .` 全绿，33 个 Schema 重新导出；真实生产续跑状态另以 GitHub Actions 与私有状态仓最终产物为准。


## 28. Reviewer 修复重试的阶段余量（2026-12-25 第五轮补丁）

续跑 `51731599238` 在 `83454bd` 上执行 8 分 32 秒，写到 `revision 10` 时失败原因不是内容不收敛退出，而是 `BudgetExceededError: Stage 'reviewer' LLM call ceiling (18) reached`。此时全局 51 次调用、1,108,424 Token，均未到全局上限；Reviewer 的 18 次调用中只有部分变为有效审查，其余用于 Provider 在 HTTP 200 下返回结构不完整时的窄修复和基础模型回退。说明把 Review 成功轮次当调用次数估预算会低估：阶段上限必须覆盖每次审查最坏情况下的多次尝试。

- 全局预算：`max_total_llm_calls` 100 → **140**，`max_total_tokens` 2400000 → **4000000**。
- 阶段硬顶：`writer` 18 → **32**，`reviewer` 18 → **36**；其余阶段不变，11 个硬顶总和 89 → **121**，全局留 19 次共享余量。
- `review.max_revision_rounds` 在 §28 当时保持 **12**（见 §29 后续调为 16）；健康路径没有提高轮数，只是让预定的 12 轮有足够调用余量跑完；预算仍是硬顶，`BudgetExceededError` 不回退、不重置记账。
- 离线同步：`config/settings.yaml`、`BudgetLimits` 默认值、`tests/test_budget.py`、`settings.schema.json`、README 与本章节；全量 182 passed、`ruff check .` 全绿（33 Schema 重新导出）。


## 29. 收敛轮次由 12 调至 16（2026-12-25 第六轮补丁）

续跑 `51733015522` 在 `b69237e` 上完成到 `revision 12`，预算仅用 57 次调用 / 1,280,388 Token（reviewer 21、writer 17；均未触及新硬顶 36/32），失败原因是 `review_revision_rounds_exhausted`。最后一轮 Reviewer 不再报 critical：`no_factual_errors`、`explains_principles`、`not_literature_review`、`boundary_conditions_included` 等通过；剩 **2 major + 2 minor**：q2 的 d 项解析把排除能量不足误写为证实时序独立有效；一处旧脚注只支持多因子调控、不支持两分生长控制框架，叶色/脱落日期必须分测；q4 总解析范围过大；学习目标 0 的“暗期时间排布”易与时序实验混淆。正文 3758 字、总体可读。说明在计划校准 + surgical revision 后质量在全线收敛，只差轮数余量。

- `review.max_revision_rounds` 12 → **16**（schema `le=16`；默认配置 16），`config/settings.yaml` 注释同步。Writer/Reviewer 阶段硬顶仍 32/36，全局 140 次 / 4,000,000 Token 不变（16 轮加修复/回退最坏需要更多 writer 余量，32 是初始 1 + 16 修订 + 15 次修复/回退；reviewer 36 给 17 次审查各最多约 2 次尝试；全局仍硬顶）。
- 测试同步：`test_config` 默认 16 且超限用例 17；`test_pipeline_phase4` 强制 revise 的耗尽轮数 16、writer/reviewer 调用各 17；`test_budget` 无需变。全量 182 passed、`ruff check .` 全绿，33 Schema 重新导出。
- 未放松 Reviewer 门禁、未手工改生产产物；下一动作仍是对同一 `resume_run_id=20261225T024250Z-5ad2ab` 从 `write_review` 续跑，验证是否在第 13–16 轮通过并完整发布。


## 30. 教学规格与证据冲突的修订闭环（2026-12-25 第七轮补丁）

续跑 `51734717951`（`76cabcb`，当时修订上限 16）在第 16 轮后以 `review_revision_rounds_exhausted` 结束，13m27s 中累计 66 次调用 / 1,513,894 Token。逐轮比对私有状态的 `selection_plan.json` 与最终稿，发现不是预算或超时，而是 **PlanAmendment 校准后的 `teaching_spec` 本身把草稿里的类比、不能覆盖全部替代解释的机制断言固化成教学要求**：例如把夜间沙漏、月光罗盘等写进 `intuition_anchors`，把个别实验或排除某一因素写成普遍纠偏。Writer 一方面被要求遵守这些锚点/误区，另一方面 Reviewer 按证据边界反对它们；`DraftArticle.revised_teaching_spec` 虽已支持写回，但原提示词把 Writer 顶层字段限制为五个正文/题目字段、又要求保留 `teaching_spec` 的例子和锚点，所以模型始终返回 `null`。结果同一类冲突在多轮修订中反复出现，耗尽轮次。

- **不放宽质量门禁、不手工修改产物**。修订仅调整写作、重校准与审稿的职责边界：
- `config/prompts/writer.md`：顶层输出纪律改为完整的 `DraftArticle` 允许字段（含 `revised_learning_plan` / `revised_teaching_spec`）；明确锚点、误区、先修桥接是教学建议而非必须保留的事实/证明义务；若某条把未证实机制、内部过程或预测写成定论，或把相关性、排除单一替代因素、个别实验误当成因果/普遍证明，或与来源/审稿冲突，必须提交 `revised_teaching_spec` 删除或改成证据允许的表述，并联动正文和全部题解。删除错误的句子或把定论降为明示的待检验假说不等于把讲解删成空话；不要整体压缩正确段落。
- `src/cognitive_engine/agents/writer.py`：同步强化 `INSTRUCTION_WRITE` / `INSTRUCTION_REVISE` / `INSTRUCTION_RECALIBRATE_PLAN`。`current_draft` 不是证据，PlanAmendment 不得把草稿里的比喻、推测或未经核对的实验解释抄进教学规格；直觉锚点只保留来源支持的现象/事实，或明确局限且不暗示未证实机制的辅助类比；无法安全表述就删除，宁可少而准确。
- `config/prompts/reviewer.md`：增加“当 `teaching_spec` 与证据边界冲突时”。证据优先；spec 不是事实清单；若某个 anchor/误区/桥接本身不实，应把它作为 issue 并要求 Writer 用 `revised_teaching_spec` 删除/弱化/修正，不能一边判不实一边因缺少该 anchor 扣 `matches_teaching_spec` / `questions_aligned_with_objectives`；清楚标注的待检验假说、几何思想实验或候选解释不要求被证明，只检查是否被误写成定论、当作后续前提或未交代边界。
- **回归测试**：`tests/test_natural_history_writing_prompts.py` 断言上述关键契约；`tests/test_pipeline_phase4.py::test_writer_can_replace_conflicting_teaching_spec_and_reviewer_sees_revision` 使用 MockRouter 验证 Writer 提交的 `revised_teaching_spec` 持久化到 `selection_plan.json`，且下一次 Reviewer 实际看到修订后的锚点。该测试证明代码写回与审稿读取链路是通的；模型是否遵从新提示仍需真实调用验证，不能用离线测试替代。
- **操作暂停**：真实生产续跑已经多次消耗大量 Token 且仍失败；离线修复与回归通过后先停止派发（不自动触发全量、不手工删改私有状态），等待用户确认后再以受控单步/小预算方式验证提示词修改，未验证前不声称第 25 天文章已发布。

**受控续跑头寸**：原上限 16 与失败 run 已累计的 `revision_count=16` 相等，若直接 `--from-stage write_review` 会在零模型调用下立即再次 `review_revision_rounds_exhausted`。因此把 `review.max_revision_rounds` 的 schema 上限 `le` 与默认配置同步提至 **24**，让同一失败 run 从第 17 轮接续，保留此前的产物、修订数、调用/Token 台账与全部 Reviewer 门禁；不允许通过清空计数或手工改产物伪造进度。

## 31. 审查触发的再次紧凑重校准（2026-12-25 第八轮补丁）

受控的本地 `write_review` 续跑（隔离状态副本，未推送、已中途中止）与线上私有快照对照后确认：单靠 `INSTRUCTION_REVISE` 要求 Writer 在 `DraftArticle.revised_teaching_spec` 中提交修正案并不可靠，模型在第 17 轮仍把 `revised_teaching_spec` / `revised_learning_plan` 返回为 `null`，`selection_plan.json` 仍是旧沙漏锚点、旧停长/光周期框架与旧碳同化例子；Reviewer 随即按旧规格继续给出 3 个 major + 2 个 minor。与此同时，`plan_evidence_calibrated=True` 又阻止了后续 `_maybe_recalibrate_plan`，形成“已校准一次就永久冻结”的循环。

还要注意触发条件：真实失败快照的 16 轮审查四个 major 分别名为「临界夜长与计时机制」「秋季衰老的适用条件与引文」「照明时序与碳同化」「飞行导航假说与证据边界」，正文并未写 `teaching_spec` / 锚点等关键词，只靠文字匹配必然漏检。因此改为结构化、确定性的严重度规则：

- `core/pipeline.py::review_requires_plan_recalibration(report)`：仅 verdict 为 revise 且非 `code_override_reason="code_hard_gate_failed"`；跳过纯 `code_hard_gate` issue；**任一 critical/major 内容问题**均触发，minor 只有明确指向计划/教学规格（关键词或字段名）才触发。`_maybe_recalibrate_plan(..., force=...)` 在 `plan_evidence_calibrated` 已为 True 时，`force=True` 仍调用紧凑 `PlanAmendment`，覆盖并持久化当前 `learning_plan` + `teaching_spec`，再让 Writer 修订；之后的 Reviewer、硬门禁与后续修订全部读取新版本。不是跳过 Reviewer、不是放宽门禁，也不改动产物 JSON。
- 预算侧：每次再次校准都计入 `learning_plan`（写手模型）；该阶段硬顶 10→**24**（真实失败 run 已用 9 次，剩 8 轮修订即使每轮都要一次紧凑再校准，也留出应对列表规范化/结构修复/回退的余量），11 阶段硬顶总和 121→**135**，全局 140 次 / 4,000,000 Token 不变。`writer` 32、`reviewer` 36 与 `review.max_revision_rounds=24` 保持不变。
- 回归：`tests/test_pipeline_phase4.py::test_later_review_conflict_forces_recalibration_after_initial_calibration` 让初始校准成功后再来两轮含 major 的审查，断言第二轮仍会再一次 `PlanAmendment`（`learning_plan` 共 3 次：初始 1 次 + 两次校准），Writer 每轮见到刚校准的教学规格，Reviewer 依次见到 v1/v2 锚点，最终 `selection_plan.json` 保留最新修正案。`test_plan_conflict_detector_targets_content_review_plan_issues` 覆盖无关键词的 major、带规格关键词的 minor、普通 minor、纯硬门禁与 pass。`tests/test_budget.py` 同步新的 `learning_plan=24` / 总和 135。
- 验证：全量离线 **186 passed**、`ruff check .` 全绿、改动文件 `ruff format --check` 通过；用线上原样 round-16 审查和本地中断前 round-17 审查验证 `review_requires_plan_recalibration` 均返回 True（此前旧关键词规则对 round-16 返回 False）。此为离线与真实快照结构验证；再次调用真实模型后的内容结果尚未据此宣称通过。
- **重校准省略检索元数据（第九轮补丁，2026-12-25）**：在干净私有状态副本上用 `CE_MAX_TOTAL_TOKENS=2200000` / 新上下文软上限 14 做受控续跑；主模型两次输出紧凑 PlanAmendment 均因 `learning_plan.research_focus:missing` 被拒并触发基础模型回退，观察回退仍在耗时后立即停止进程，未把该副本产物发布。`research_focus` 只在检索前使用，研究完成后不应成为重校准模型必填遗漏的反复烧调用点：`PlanAmendment` 现对省略或 `null` 的该字段，从修正案自身的 `core_questions` / `learning_objectives` 按顺序截到 120 字内派生至少三条（仍保持 4~120 字、唯一且最多取三条；不足时用「核心事实与证据边界」「关键机制及因果证据」「例外条件与常见误解」兜底）；`causal_chain_sketch` 仍使用既有的空串默认。显式空/过短/重复/超限列表、缺少其它必填字段、过短 `core_thesis` 等照旧抛 Pydantic 校验错误，不修改或手工修正任何运行产物。运行时 `INSTRUCTION_RECALIBRATE_PLAN` 同步把 LearningPlan 五个字段逐字列出，并明确重校准也不能省/空/写 null `research_focus`。新增回归 `test_plan_amendment_rebuilds_omitted_research_focus_from_replacement_plan` 覆盖省略与 null、显式非法值和提示字段清单。全量离线 **187 passed**、`ruff check .` 全绿、导出 33 个 Schema；尚未根据真实模型结果宣称闭环通过，是否继续付费受控验证由用户决定。
- 操作纪律：用户明确要求先修完并测试，禁止准备好前反复跑全量烧尽 Token（用户指示原文见会话记录：先解决问题并测试好，再在有明确预算/中止方案下跑）。中断的本地副本为临时验证资产，不能作为发布源；未获新的明确信号前不再自动派发任何付费全量续跑，不修改线上私有状态或 Pages。
