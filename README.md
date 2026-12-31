# Cognitive Evolution Engine

每天一篇博物科普，外加一套随读者反馈持续校准的学习闭环。

Cognitive Evolution Engine（CEE）驱动线上科普站 **[Horizons](https://hisoutenshi.uk/horizons/)**。它用 7 个 LLM Agent 在固定 DAG、确定性代码规则与预算上限下协作，完成选题、查重、难度评估、检索研究、写作、审校、知识库更新与静态站发布；读者做完文章附带的客观题并提交反馈后，私有学习者画像随之更新，影响下一天的教学深度与讲解方式。

- **线上站点**：<https://hisoutenshi.uk/horizons/>（Cloudflare Cron 每日北京时间 04:00 触发）
- **运行环境**：Python `>=3.13,<3.14`
- **开源许可**：代码 [AGPL-3.0-only](LICENSE)

Horizons 上已经由正式管线发表的文章，可以直接看风格与排版：

- [手指一碰掉渣：青铜器为什么会"生病"](https://hisoutenshi.uk/horizons/articles/20261227-bronze-disease-chloride-corrosion/)
- [一本正经的填空——语言模型为什么会编造一篇查无此文的论文](https://hisoutenshi.uk/horizons/articles/20261226-llm-hallucination-overfitting-prior/)
- [古戏台的无声设计：一套没有话筒的扩音系统](https://hisoutenshi.uk/horizons/articles/20261225-ancient-opera-stage-acoustics/)

---

## 目录

- [写作定位：博物科普](#写作定位博物科普)
- [系统如何运转](#系统如何运转)
- [客观反馈与学习者画像](#客观反馈与学习者画像)
- [代码、公开产物与私有状态](#代码公开产物与私有状态)
- [线上自动化](#线上自动化)
- [快速开始](#快速开始)
- [配置模型与密钥](#配置模型与密钥)
- [CLI 参考](#cli-参考)
- [仓库结构](#仓库结构)
- [测试与质量检查](#测试与质量检查)
- [许可证与第三方资源](#许可证与第三方资源)

---

## 写作定位：博物科普

CEE 写的是**博物科普**：事物和现象本身是主角，读者是聪明、好奇的外行。

- **从具体的东西开场**：一件器物、一种反常现象、一个小谜题，沿着 `causal_chain_sketch` 给出的因果链一步步讲到机制与来龙去脉。
- **讲故事的秩序，避开文献综述腔**：正文按 `背景—方法—结果—讨论` 之外的叙事结构组织，不堆样本量、实验分组、统计指标或作者年份；资料来源以 `[^src_...]` 脚注落在对应事实后面。
- **严谨体现在讲对因果**：不跳步、不夸大，把已知和未知分清楚。Reviewer 设有「严禁防御性措辞与防御性审稿」规则，修改直接落在原句上，不靠叠免责声明凑稳妥。
- **题目考理解与迁移**：自测题围绕机制理解和举一反三设计，而不是考实验数字记忆；正确答案之外，每个选项都预生成 `note`、`misconception` 与解析。
- **长度与修订**：目标正文 2200～12000 字符（`config/settings.yaml` 可调）。Writer 的修订采用外科手术式最小改动；证据与教学建议冲突时以证据为准，并可同步提交 `revised_teaching_spec` / `revised_learning_plan` 修正案。

提示词集中在 [`config/prompts/`](config/prompts/)，其中 [writer.md](config/prompts/writer.md) 与 [reviewer.md](config/prompts/reviewer.md) 最能代表当前的成稿标准。

### 每日封面

[24 幅本地插画](static/img/horizons/)用同一本展开的书串起不同风景，用于刊物封面，与正文的证据图解分开。渲染器按日期和文章 ID 从旧到新处理，以文章 ID 的稳定散列从本轮剩余插画里抽取。每 24 篇用完一轮，换轮时避开前三篇，确保首页四篇图案各异。重复构建和按日期追加文章保留旧图。补入更早的文章、删除文章或调整图库顺序会影响后续分配。

首页、档案、学科和详情页共用同一份分配结果。无需额外模型调用、远程图片、定时任务或私有状态。

### 随文图解与 Commons 配图

- **结构化图解**：Writer 可在正文用 `[[visual:id]]` 放置每篇 0～4 幅图解，支持 `steps`（步骤）、`compare`（对比）、`bars`（条形，百分比按 0～100 全量程绘制）与 `explore`（交互探索）四种类型，数据须来自当篇允许引用的来源。
- **实物照片与博物插图**：`commons` 图位每篇最多 2 个。审稿后由 `src/cognitive_engine/research/commons.py` 通过 Wikimedia OAuth client credentials 检索，筛选公有领域（PD）、CC0、CC BY、CC BY-SA 且署名清晰的 JPEG/PNG/WebP。图片以远程链接由读者浏览器直连 Wikimedia 加载，页面同时展示署名与许可；未配置凭据或未找到合适图片时自动省略该图位。

每篇文章记录 `ArticleCredits` 并在详情页展示：首位 Writer 模型为作者（author），Reviewer 模型为编辑（editors），Explorer / Planner 模型为策划（planners）。

---

## 系统如何运转

### 七个 Agent 与分工

| Agent | 主要职责 |
| --- | --- |
| Explorer | 给出探索提示与候选主题 |
| Planner | 价值评估、语义判重、生成学习计划（LearningPlan） |
| ZPD Assessor | 结合学习者上下文评估最近发展区，产出教学规格（TeachingSpec） |
| Researcher | 制定检索计划、综合核验后的证据库 |
| Writer | 撰写正文、图解、自测题与预生成解析，按审稿意见最小修订 |
| Reviewer | 按 12 项检查审稿，关注因果链、博物叙事、证据与题目对齐 |
| Knowledge Updater | 提炼概念、理论与关键词，更新知识库与探索覆盖 |

模型负责语言与语义判断；打分公式 `S(c)`、分类标签合法性、Schema 校验、向量索引、选题覆盖统计、检索配额、客观题判分、画像更新、预算计费、HTML 渲染与 Git 提交全部由 Python 代码执行。LLM 只产出结构化 JSON，由代码校验后落盘。

### 每日十阶段 DAG

固定阶段定义在 `src/cognitive_engine/schemas/common.py` 的 `DAILY_STAGE_NAMES`：

```
explore → candidates → score → dedup → zpd → select_plan → research → write_review → knowledge_update → publish
```

1. **探索与候选（`explore` / `candidates`）**：结合近期窗口（默认 30 天）与学科配重提出候选主题。分类体系在 [`config/disciplines.yaml`](config/disciplines.yaml)：13 个正式一级门类共享 1/13 配重，下设 113 个固定二级标签；第 14 个 `buffer_emerging` 作为 `target_share=0` 的新议题兜底，仅在与现有门类都不沾边时单独使用。
2. **价值评估与判重（`score` / `dedup`）**：Planner 评估价值，代码计算选题分与覆盖统计，并用向量检索检查与历史文章、概念的实质重复。Planner 最多触发 1 次顺位重规划（单日最多依次尝试 2 个主题）。
3. **ZPD 与学习计划（`zpd` / `select_plan`）**：ZPD Assessor 只产出「怎么教」的 `TeachingSpec`，参与难度与讲法设计，不参与选题打分。`select_plan` 锁定当日选题与计划。
4. **研究（`research`）**：固定三步——LLM 生成检索计划 → 代码执行检索、抓页与来源核验 → LLM 综合证据库。默认使用 Tavily 网页搜索与 OpenAlex / Crossref 学术检索；每轮上限 8 次查询 / 15 次抓页，全程累计上限 24 / 45；最终保留至多 12 个来源，至少核验 4 个（基础来源 ≥1、证据来源 ≥1）。
5. **写作与审校（`write_review`）**：
   - Writer 初稿先过代码硬门禁 `check_draft_hard_gates`，通过后交给 Reviewer 做 12 项检查；`literature_review_tendency=strong`、critical issue、硬门禁未过或题目不对齐会由代码直接判为 `revise`。
   - 需要修订时，若存在 critical/major 内容问题或明确的计划冲突（纯代码硬门禁除外），先运行一次紧凑的 `PlanAmendment` 重校准并持久化 `selection_plan.json`，再交给 Writer 修订。
   - `max_revision_rounds` 当前默认为 **3**：前几次修订后回到 Reviewer 复审；达到上限的最后一次修订稿直接接受为 `draft_final.json`。
6. **知识更新与发布（`knowledge_update` / `publish`）**：Knowledge Updater 更新概念、理论与关键词；发布阶段完成 Commons 配图、数据硬门禁、内部链接检查、隐私扫描、原子目录替换与静态站渲染。

### 上下文隔离与向量记忆

- 选题、价值评估、判重和研究的输入来自公开知识状态与文章历史；只有 ZPD Assessor 和 Writer 会读取由 `scripts/derive_learner_context.py` 从私有画像裁剪出的 `learner_context.json`。
- 向量层以 `data/embeddings/embeddings.sqlite` 为持久事实源（保存 L2 归一化 float32 BLOB 与元数据），用 FAISS `IndexIDMap2(IndexFlatIP)` 做精确余弦 Top-K 检索。索引分 `article_title`、`article_summary`、`concept_description`、`topic_description` 四个命名空间，带模型/维度指纹校验，FAISS 文件异常时可从 SQLite 重建。
- **有界预算与断点恢复**：默认全局预算为 140 次 LLM 调用、4,000,000 tokens、$2 成本上限。每个阶段产物都是 checkpoint；`--resume` / `--from-stage` 续跑时沿用已记录的预算消耗与 `revision_count`。

---

## 客观反馈与学习者画像

每篇文章附带目标 6 题的自测题（代码校验范围 4～8 题，默认多选题概率 0.35）。

- **答题零门槛**：选项在前端用 Fisher–Yates 随机打乱，作答后本地判卷并展开预生成的解析，不需要登录，也不产生额外 LLM 调用。
- **四态置信度**：每题除了选项，还可勾选「拿不准（大概推断）」或「完全不会」，对应四态 `confidence_state` 权重矩阵——猜对和真正掌握对画像的影响分开计算。
- **难度双轴自评**：文章开头可给「知识点难度」和「语言难度」各打 1～5 分，两个分数都填好后随反馈一起提交，用于 EWMA 校准后续难度判断。
- **反馈链路**：
  - 页面本地判卷 → 读者主动提交 → Cloudflare Worker 校验 GitHub OAuth 会话（当前仅开放给 Owner `Hisou-Tenshi`）→ 发送 `repository_dispatch: feedback-submitted` → `.github/workflows/feedback.yml` 再次校验触发者与 payload 身份 → 在 runner 内判分、更新私有画像与 EWMA → 推送私有状态仓。
  - 本地也可以用 `cognitive-engine feedback submit --file answer.json` 直接判分、更新本地私有画像并查看复习建议，用 `feedback list` / `feedback review` 查询记录与预生成讲解。

---

## 代码、公开产物与私有状态

CEE 把代码、公开内容与私有学习状态放在三个清晰的位置：

| 位置 | 内容 |
| --- | --- |
| 代码仓 `Hisou-Tenshi/cognitive-evolution-engine` | Python 源码、Prompt、配置、JSON Schema（33 个）、测试。仓库内的 `data/` 是干净的初始种子数据。 |
| Pages 仓 `Hisou-Tenshi/Hisou-Tenshi.github.io` 的 `horizons/` 子路径 | 正式发布的公开文章、知识库、探索记录、向量库与静态 HTML/CSS/JS。 |
| 私有状态仓 `Hisou-Tenshi/cognitive-evolution-engine-state` | `feedback/`（作答、难度自评、学习者画像）与 `runtime/`（Context、阶段 checkpoint、运行日志、dry-run 预览）。本地私有文件权限为 `0600`。 |

隐私边界由代码和目录隔离共同落实：

- 私有目录必须位于公开代码仓目录之外，可通过 `cognitive-engine check-privacy-boundary` 和 `validate-config --require-private-state` 检查。
- dry-run 的所有输出都写入私有 `runtime/runs/<run_id>/`，其中静态站预览在 `runtime/runs/<run_id>/dry_run_preview/site`；公开数据目录保持原样。
- 正式发布前经过 `PublicationGate` 数据硬门禁、内部链接检查和隐私扫描；`data/articles`、`data/knowledge`、`data/exploration`、`data/embeddings` 与 `site` 五个公开目录通过两步 rename 原子提交，并带 Journal 回滚与崩溃恢复。CLI 输出经过 `PrivacyGuard` 脱敏。

---

## 线上自动化

### 每日发文：Cloudflare Cron → GitHub Actions → Pages 仓

- Cloudflare Cron 表达式 `0 20 * * *`（UTC，即北京时间 04:00）向代码仓发送 `repository_dispatch: daily-run`，payload 为 `dry_run: false, live_llm: true`。
- [`.github/workflows/daily-run.yml`](.github/workflows/daily-run.yml) 检出代码仓，并在 `$RUNNER_TEMP`（公开工作区之外）准备 Pages 仓与私有状态仓，然后运行管线：
  - 正式产物只推送到 Pages 仓的 `horizons/` 目录；
  - 私有状态在 `always()` 步骤中同步回私有仓，失败或中断的 run 也保留进度；
  - 设置 `CE_SYNC_AGENT_CHECKPOINTS=true` 时，每个 Agent 阶段 checkpoint 也会实时同步到私有仓。
- 手动在 GitHub Actions 页面触发 `daily-run.yml`（`workflow_dispatch`）默认使用真实 LLM / Embedding / 搜索接口做隔离 dry-run（`dry_run: true, live_llm: true`），也可以填写 `resume_run_id` 和 `from_stage` 从指定阶段续跑正式任务。

### 反馈中继与手动派发：Cloudflare Worker

[`cloudflare/`](cloudflare/) 是一个零运行时依赖的 Cloudflare Worker，负责持有 OAuth client secret、session 密钥和 GitHub dispatch token，避免把这些凭据放进静态站。

- 登录方式：仅限指定 GitHub 账号的 OAuth 登录，签发 HMAC 签名的 `HttpOnly` Cookie；跨站 Cookie 被浏览器拦截时，自动走一次性 fragment ticket + `sessionStorage` verifier 的回退流程。
- 端点：`GET /healthz`、`/api/auth/login`、`/api/auth/callback`、`/api/auth/logout`、`GET /api/me`、`POST /api/feedback`、`POST /api/dispatch`。
- 部署、Secrets 配置（`GITHUB_DISPATCH_TOKEN`、OAuth Client ID/Secret、`SESSION_SECRET`）和接口细节见 [cloudflare/README.md](cloudflare/README.md)。

---

## 快速开始

### 1. 安装

需要 Python 3.13：

```bash
git clone https://github.com/Hisou-Tenshi/cognitive-evolution-engine.git
cd cognitive-evolution-engine
python3.13 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

安装后会得到 `cognitive-engine` 命令（也可写成 `python -m cognitive_engine.cli`）。

### 2. 零密钥离线跑通全流程

默认的 `run --dry-run` 使用离线 Mock Provider，不需要任何 API Key。私有状态目录要放在仓库目录之外：

```bash
cognitive-engine validate-config

cognitive-engine run \
  --dry-run \
  --private-state-dir ../cee-local-state
```

命令结束时输出 JSON 结果，`preview_site_relpath` 给出本次 dry-run 的静态站预览位置（相对于私有状态目录）。在浏览器里看预览：

```bash
cognitive-engine serve \
  --site-dir ../cee-local-state/runtime/runs/<run_id>/dry_run_preview/site
```

浏览器打开 `http://127.0.0.1:8000`（`serve` 只监听 `127.0.0.1`，可用 `--port` 换端口）。

### 3. 用真实模型做隔离 dry-run

复制 [`.env.example`](.env.example) 为 `.env` 并填入 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL` 等配置（`load_settings()` 会自动读取 `.env`）。需要网页检索时再加上 `TAVILY_API_KEY`：

```bash
cp .env.example .env
# 编辑 .env 后：
cognitive-engine run \
  --dry-run \
  --live-llm \
  --private-state-dir ../cee-local-state
```

真实接口产生的文章、研究报告与预览站点同样只写进 `../cee-local-state`。若要加 Wikimedia Commons 配图，在 `.env` 中设置 `WIKIMEDIA_KEY`（OAuth2 Client ID）和 `WIKIMEDIA_SECRET`。

### 4. 渲染公开数据与本地正式发布

```bash
# 用 data/ 中的公开 JSON 构建 site/ 并检查内部链接
cognitive-engine build-site
cognitive-engine serve

# 在本地直接执行真实管线并写入公开 data/ 与 site/
cognitive-engine run \
  --no-dry-run \
  --private-state-dir ../cee-local-state
```

Horizons 的分享卡片沿用各页描述，文章页自动使用文章摘要。全站共用一张 512 × 512 的分享图 `static/img/share-logo.png`，由 `static/favicon.svg` 的标志加纸色方底导出。更换标志时请同步更新这两个文件。

---

## 配置模型与密钥

配置文件与优先级：

1. `config/settings.yaml`：模型、Embedding、预算、审稿轮数、研究配额、题目数量与站点路径等默认值。
2. `.env` 或进程环境变量：覆盖 `settings.yaml`，优先级为 **进程环境变量 > `.env` > `settings.yaml`**。

### LLM 路由与回退

默认接入 OpenAI-compatible API，支持流式输出、JSON Schema `response_format`（网关不支持时自动降级）与瞬时错误指数退避重试（默认 2 次，HTTP 408/409/425/429/5xx 和超时重试；模型拒答立即切换下一线路）。

线路回退顺序：

```
阶段专属覆盖 → 角色专属第二顺位（如 EXPLORER_SECONDARY_*）→ 基础 llm 配置 → LLM_SECONDARY_* → 可选应急角色（LLM_EMERGENCY_FALLBACK_ROLE）→ DEEPSEEK_OFFICIAL_API_KEY
```

- **按 Agent 覆盖**：7 个前缀 `EXPLORER_`、`PLANNER_`、`ZPD_`、`RESEARCHER_`、`WRITER_`、`REVIEWER_`、`KNOWLEDGE_UPDATER_` 各自支持 `_PROVIDER`、`_BASE_URL`、`_MODEL`、`_API_KEY`、`_TEMPERATURE`、`_MAX_OUTPUT_TOKENS`。例如 `WRITER_MODEL` 只改 Writer 的模型。Explorer 额外支持 `EXPLORER_SECONDARY_*`（需独立 `EXPLORER_SECONDARY_API_KEY`），作为紧随 `EXPLORER_*` 之后的专属第二顺位。
- **按调用点覆盖**：在 `settings.yaml` 的 `llm.stage_overrides` 中按 11 个细粒度调用键配置，例如 `explorer_hints`、`explorer_candidates`、`value_assess`、`dedup_judge`、`learning_plan`、`zpd`、`research_plan`、`research_synthesize`、`writer`、`reviewer`、`knowledge_updater`。
- **跨主机 Key 保护**：覆盖 `base_url` 导致请求发往不同 host 时，必须同时指定该角色自己的 `api_key_env`，默认 LLM Key 不会被发到另一家网关。

### Embedding 与第三方服务

| 环境变量 | 用途 |
| --- | --- |
| `EMBEDDING_API_KEY` / `EMBEDDING_BASE_URL` / `EMBEDDING_MODEL` | Embedding 服务；默认维度 2560，`EMBEDDING_SEND_DIMENSIONS=true` 显式传递维度 |
| `TAVILY_API_KEY` | Researcher 网页搜索 |
| `WIKIMEDIA_KEY` / `WIKIMEDIA_SECRET` | Wikimedia Commons OAuth2 client credentials；留空则跳过 Commons 图片检索 |
| `CE_PRIVATE_STATE_DIR` | 本地私有状态目录（替代 `--private-state-dir`） |
| `CE_PRIVATE_STATE_REPO` | 私有状态仓 `owner/name` |

在 GitHub Actions 正式环境中，还需要配置 `PRIVATE_STATE_TOKEN`（用于读写私有状态仓与推送 Pages 仓的最小权限 Fine-grained PAT）以及 Worker 侧使用的 dispatch token。完整变量注释见 [`.env.example`](.env.example)。

---

## CLI 参考

| 命令 | 说明 |
| --- | --- |
| `cognitive-engine validate-config [--require-private-state]` | 校验 `settings.yaml` 与学科分类表，打印模型、预算、审稿轮数等摘要 |
| `cognitive-engine export-schemas [--output-dir schemas]` | 从 Pydantic 模型导出 JSON Schema 到 `schemas/` |
| `cognitive-engine check-privacy-boundary --private-state-dir PATH` | 检查私有状态目录与公开仓库的隔离关系 |
| `cognitive-engine run [--dry-run \| --no-dry-run] [--live-llm]` | 运行十阶段日更 DAG；默认离线 Mock dry-run |
| `cognitive-engine run --resume RUN_ID [--from-stage STAGE]` | 续跑指定运行，可从任一合法阶段名开始 |
| `cognitive-engine run --target-date YYYY-MM-DD` | 指定目标日期运行 |
| `cognitive-engine build-site [--public-data-dir DIR] [--output-dir DIR]` | 从公开 JSON 数据渲染静态站（默认 `data/` → `site/`），执行数据门禁与链接检查 |
| `cognitive-engine serve [--site-dir DIR] [--port 8000]` | 在 `127.0.0.1` 只读预览静态站 |
| `cognitive-engine feedback submit --file answer.json [--source cli\|web_export]` | 本地判分、更新私有画像并显示讲解 |
| `cognitive-engine feedback list` | 列出已保存的反馈记录 ID |
| `cognitive-engine feedback review --article-id ARTICLE_ID` | 查看某篇文章预生成的答题讲解 |

---

## 仓库结构

```text
├── config/
│   ├── settings.yaml          # 运行参数、预算、审稿轮数、LLM 回退与检索配额
│   ├── disciplines.yaml       # 14 个一级门类与 113 个固定二级标签
│   └── prompts/               # 7 个 Agent 的提示词
├── cloudflare/                # GitHub OAuth + 反馈/派发中继 Worker（含独立 README 与测试）
├── data/                      # 初始公开种子数据（正式站点数据发布在 Pages 仓 horizons/）
├── docs/                      # 架构设计与数据契约文档（含设计演进记录）
├── schemas/                   # 导出的 JSON Schema（33 个）
├── scripts/                   # 发布、私有状态同步、learner_context 裁剪与站点验证脚本
├── src/cognitive_engine/
│   ├── agents/                # 7 个 Agent 实现
│   ├── core/                  # 十阶段 DAG、预算、重试、断点恢复与 PrivacyGuard
│   ├── feedback/              # 客观判分、置信度权重、画像更新与讲解组装
│   ├── knowledge/             # 文章、概念、理论与关键词存储
│   ├── providers/             # OpenAI-compatible LLM、Embedding 与离线 Mock Provider
│   ├── publishing/            # Jinja2 静态渲染、nh3 消毒、发布门禁与原子提交
│   ├── research/              # 检索、网页抓取、学术来源与 Wikimedia Commons 配图
│   ├── retrieval/             # FAISS + SQLite 向量索引与自愈
│   ├── schemas/               # Pydantic 数据模型
│   ├── selection/             # 学科分类、选题打分 S(c) 与覆盖统计
│   └── cli.py                 # `cognitive-engine` 入口
├── static/                    # 样式、交互 JS、本地 vendor KaTeX 与字体
├── templates/                 # Jinja2 页面模板与 `_visual.html` 图解渲染
└── tests/                     # Python 测试套件
```

延伸阅读：

- [`docs/architecture.md`](docs/architecture.md)：架构设计原则与详细机制（包含各 Phase 的演进记录，个别阶段状态描述反映当时进度）。
- [`docs/data-schemas-draft.md`](docs/data-schemas-draft.md)：数据实体与字段契约。
- [`cloudflare/README.md`](cloudflare/README.md)：Worker 的 OAuth、Cookie、API 与部署说明。
- 静态站前端体验：纸墨与朱砂配色的 Horizons 视觉、离线可用的本地 KaTeX 公式、内容指纹静态资源、公开题面本地判卷与答案解析。

---

## 测试与质量检查

```bash
pytest                                  # Python 测试（254 项）
pytest --cov=cognitive_engine           # 覆盖率（当前总覆盖率 90%）
ruff check .                            # Lint

cd cloudflare && node --test            # Worker 测试（66 项，使用 Node 内置 test runner）
```

---

## 许可证与第三方资源

- **代码**：[AGPL-3.0-only](LICENSE)。
- **本地 vendor 前端资源**：KaTeX 使用 MIT 许可证；随附字体使用 SIL Open Font License。
- **文章文本**：发布在 hisoutenshi.uk 上的原创网站文本适用主站[服务条款与内容许可](https://hisoutenshi.uk/terms-and-conditions/#content-license)。
- **Wikimedia Commons 图片**：各图按其自身的公有领域或 CC 许可证使用，署名与许可随图展示；加载与重用方式遵循 [Wikimedia 重用与热链接规范](https://commons.wikimedia.org/wiki/Commons:Reusing_content_outside_Wikimedia)。
