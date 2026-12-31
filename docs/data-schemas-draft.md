# Cognitive Evolution Engine — 数据实体与 JSON Schema（修订稿 v1.3）

> 反馈机制已更新。下文的出题、判卷与题目审校描述仅作历史记录。现行版本见[读后问卷与学习者画像](../README.md#读后问卷与学习者画像)及 [v2 提交格式](../schemas/survey_submission.schema.json)。

> 配套文档：`docs/architecture.md`（v1.2）
> 本文档定义全部 11 个任务书指定实体、过程实体、**双仓持久化位置**与 ID 规范。
> v1.1 变更要点：反馈由主观三题改为客观单/多选题（题量 4~8 可配，默认 6）+ 四态把握度 `confidence_state`；画像数值更新完全由代码判分与权重矩阵完成；画像、反馈记录与运行状态存于独立**私有仓库**，公开仓库仅存放客观文章与知识状态。
> **v1.3 变更要点（Phase 7 第二补丁）**：① 反馈增加可选的两轴自评 `DifficultyRatings`（`knowledge_difficulty` / `language_difficulty`，均 1..5 且出现时两项必须齐全）；`FeedbackRecord` 增 `difficulty_ratings`（可为 null）与 `learner_profile_updated`（默认 false）。不完整自评在输入 Schema 即被拒绝，旧的不带自评的提交仍兼容。② 新增私有 `LearnerContext`（`schemas/learner_context.schema.json`）与私有 `profile/learner_context.json`；当前代码导出 **33 个**权威 Draft 2020-12 Schema（历史阶段数量见下文各阶段的实测记录）。③ 学科分类 v2：14 门类（13 个正式 + 1 个开放缓冲区 `buffer_emerging`）、13 个正式门类共 113 个固定二级标签，未知标签只允许挂到独立使用的缓冲区，详见 §4.1/4.2。
> **v1.2 变更要点（Phase 3 落地）**：① 向量存储改为 **FAISS + SQLite**（`embeddings.sqlite` 存 L2 归一化 float32 BLOB + 4 个 `<namespace>.faiss` 文件，`EmbeddingManifest` 含 `backend="faiss_sqlite"` 与 `format_version=2`、`revision`）；② 取消 `MistakeExplanation` 运行时 LLM Schema/Agent，改为出题阶段预生成 `Option.note` / `Option.misconception` / `Question.explanation`，反馈后纯代码组装 `QuestionReviewBundle`（不导出为 LLM 输出 Schema）；③ 全部实体已在 `src/cognitive_engine/schemas/` 以 Pydantic v2 `StrictModel` 实现并通过代码导出 **22 个**权威 Draft 2020-12 JSON Schema 至 `schemas/*.schema.json`（`StrictModel` 统一 `extra="forbid", str_strip_whitespace=True`，并带跨字段 `model_validator` 约束）。

---

## 1. Schema 工程策略

1. **唯一事实源**：Phase 2~3 在 `src/cognitive_engine/schemas/` 中用 **Pydantic v2** 定义实体，统一 `model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)`（拒绝未知字段——例如前端导出若被篡改夹带未知字段将直接拒绝；判分所需 `is_correct` 根本不在输入模型字段中，天然防止伪造）。
2. **标准 JSON Schema 导出与校验**：`model_json_schema()` 导出 **Draft 2020-12** 到仓库根 `schemas/*.schema.json`（CLI `export-schemas` 生成，测试保证同步）。落盘 JSON 与 LLM 输出用 `jsonschema` 校验。
3. **版本字段**：顶层持久化 JSON 含 `"schema_version": 1`（前端导出的反馈交换文件用 `"format_version": 1` 区分）。不兼容升级走纯函数迁移。
4. **代码派生字段**：`schema_version`、时间戳、ID、判分结果 `is_correct`、权重 `weight_applied`、画像 `mean`/`evidence_weight`/`confidence` 等派生字段全部由代码计算回填，不接受 LLM 或前端传入值。

---

## 2. 通用约定与 ID 规范

| 字段 / 标识 | 格式与生成规则（全部由固定代码生成/清洗） | 示例 |
|---|---|---|
| `discipline_id` | 受控一级门类 ID，`^[a-z][a-z0-9_]{1,63}$` | `"math_natural_sciences"`, `"engineering_technology_information"` |
| `subdiscipline_id` | 二级基础标签 ID（固定词表全局唯一）；缓冲区允许新的 snake_case ID，`^[a-z][a-z0-9_]{1,79}$` | `"physics"`, `"ai_governance_emerging"`（后者待审） |
| `keyword_id` | `"kw_" + sha256(canonical_utf8)[:10]` | `"kw_8f21a09b3c"` |
| `canonical` (关键词) | NFKC → 去首尾空白 → 折叠空白 → 英文小写 | `"information entropy"` |
| `concept_id` | `"cpt_" + sha256(canonical_name)[:12]` | `"cpt_4a9e1f02b83d"` |
| `theory_id` | `"thy_" + sha256(canonical_name)[:12]` | `"thy_77b0c12e91aa"` |
| `source_id` | `"src_" + sha256(规范化DOI小写或规范化URL)[:12]` | `"src_c91e4d70a8b2"` |
| `candidate_id` / `topic_id` | 候选创建时 `"cand_" + sha256(candidate_title + run_id)[:12]`，选中发布后沿用不变 | `"cand_19b03fa2c411"` |
| `article_id` | `<publish_date YYYYMMDD>-<ascii_slug>`（冲突加 `-2` 等后缀） | `"20261225-information-entropy"` |
| `run_id` | UTC `YYYYMMDDTHHMMSSZ` + `"-"` + `secrets.token_hex(3)` | `"20261225T013000Z-a1b2c3"` |
| `question_id` | 题内序号 `"q1"` ~ `"q8"`（正则 `^q[1-8]$`；默认目标 6 题） | `"q1"`, `"q6"` |
| `option_id` | 题内稳定选项标识 `"o1"` ~ `"o5"`（代码规范化重编；**选项顺序打乱时 `option_id` 不变**） | `"o3"` |
| `feedback_id` | **`"fb_" + sha256(article_id + canonical_responses_json)[:16]`**（**不含时间戳**，内容相同重复导入幂等不重复加分） | `"fb_09c31e88a72d4102"` |
| 时间字段 | UTC ISO 8601 带 `Z`；纯日期 `YYYY-MM-DD`（按 `runtime.timezone`） | `"2026-12-25T01:30:00Z"` |
| `exploration_mode` | `deepening` / `adjacent` / `interdisciplinary` / `frontier` | `"interdisciplinary"` |
| `ability_dimension` | `concept`（概念理解）/ `mechanism`（原理解释）/ `transfer`（知识迁移） | `"mechanism"` |
| `question_type` | `single_choice` / `multiple_choice` | `"single_choice"` |
| `confidence_state` | `sure` / `guessing` / `unknown_unreadable` / `unknown_unsolvable` | `"guessing"` |

---

## 3. 双仓持久化文件布局总览

代码通过 `StatePaths` 抽象解析两个根目录：
- `public_data_dir`：默认 `<公开仓库>/data/`。
- `private_state_dir`：由环境变量 `CE_PRIVATE_STATE_DIR` 或 `--private-state-dir` 指定（**必须在公开仓库工作区外部**，代码强制校验防误写；CI 中位于工作区 `.private-state` 时，须先写入 `.git/info/exclude` 并通过 `git ls-files` 隔离自检，且提交公开仓只走显式白名单路径）。

| 逻辑路径（相对各自根目录） | 顶层类型 | 物理归属 | 原子写入 / 交换边界 |
|---|---|---|---|
| `<public>/data/articles/index.json` | `ArticleIndex` | 公开仓 | **公开侧 5 目录交换集合** |
| `<public>/data/articles/<article_id>.json` | `Article`（含 `topic`、`sources`、`questions`、`body_markdown`） | 公开仓 | **公开侧 5 目录交换集合** |
| `<public>/data/knowledge/concepts.json` | `ConceptRegistry` | 公开仓 | **公开侧交换集合** |
| `<public>/data/knowledge/theories.json` | `TheoryRegistry` | 公开仓 | **公开侧交换集合** |
| `<public>/data/knowledge/keywords.json` | `KeywordRegistry` | 公开仓 | **公开侧交换集合** |
| `<public>/data/knowledge/deltas/<article_id>.json` | `KnowledgeDeltaArchive` | 公开仓 | **公开侧交换集合** |
| `<public>/data/exploration/state.json` | `ExplorationState` | 公开仓 | **公开侧交换集合** |
| `<public>/data/exploration/candidates.json` | `TopicCandidatePool` | 公开仓 | **公开侧交换集合** |
| `<public>/data/embeddings/manifest.json` | `EmbeddingManifest` | 公开仓 | **公开侧交换集合** |
| `<public>/data/embeddings/embeddings.sqlite` | SQLite（`meta` + `vectors` 表，存 float32 BLOB 向量） | 公开仓 | **公开侧交换集合**（SQLite 为事实源） |
| `<public>/data/embeddings/<namespace>.faiss`（4 个） | FAISS `IndexIDMap2(IndexFlatIP)` 二进制索引 | 公开仓 | **公开侧交换集合**（损坏/漂移时自动从 SQLite 重建） |
| `<public>/site/**` | 静态 HTML/CSS/JS/字体 | 公开仓 | **公开侧交换集合**（与 `data` 4 目录合计 5 个交换单元） |
| `<private>/profile/learner_context.json` | `LearnerContext`（人工精选、规范化的学习上下文 + 难度校准） | **私有仓** | 单文件原子写；由 `profile/learner_profile.json` 白名单派生，反馈带完整自评时原子更新校准 |
| `<private>/profile/learner_profile.json` | 人工整理的真实个人背景原件（provenance，不是引擎输入语言模型的内容） | **私有仓** | 只读；不进入任何 prompt/公开仓/日志 |
| `<private>/feedback/domain_profiles.json` | `DomainProfileStore` | **私有仓** | 单文件原子写（写 `.tmp` + `os.replace`），独立 Git 仓提交推送 |
| `<private>/feedback/records/<feedback_id>.json` | `FeedbackRecord` | **私有仓** | 单文件原子写，独立 Git 仓提交推送 |
| `<private>/runtime/run_state.json` | `RunStatePointer` | **私有仓** | 单文件原子写 |
| `<private>/runtime/runs/<run_id>/state.json` | `RunState` | **私有仓** | 单文件原子写 |
| `<private>/runtime/runs/<run_id>/artifacts/*.json` | 各阶段 Schema | **私有仓** | 单文件原子写 |
| `<private>/runtime/runs/<run_id>/events.jsonl` | JSONL 脱敏事件行 | **私有仓** | 追加写 |

初始提交时，公开仓 `data/` 已落盘合法空 JSON（Phase 5 完成：`articles/index.json`、`knowledge/{concepts,theories,keywords}.json`、`exploration/{state,candidates}.json`，`data/embeddings/` 为空目录待首次发布生成），私有仓骨架也预置空的 `domain_profiles.json` 使首次运行开箱即用。两仓通过公开 `Article.run_id` 做启动对账恢复（见架构文档 §12.2）。

---

## 4. 11 个核心实体定义

### 4.1 Discipline 与 4.2 Subdiscipline

存于 `config/disciplines.yaml`（受控配置，人工审核修改；运行时加载并校验自身合法性与双向引用一致）。

`Discipline`：`discipline_id`（ID 正则）、`name_zh`、`name_en`、`description`、`target_share`（可选，≥0，默认按剩余份额在未显式配置的门类间均分；当前前 13 个正式门类各 1/13，`buffer_emerging` 显式 `0.0` 不占配重）、`subdisciplines`（固定二级基础标签列表）、`accepts_unlisted_tags`（可选布尔，默认 `false`；为 `true` 时允许该门类作为开放标签池，只有此时 `subdisciplines` 可以为空）、`reference_standard`（可选，如 OECD FOS 编码）。当前 v2：13 个正式门类共有 113 个固定标签且必须非空，`buffer_emerging` 是唯一 `accepts_unlisted_tags: true` 的兜底门类。

`Subdiscipline`：`subdiscipline_id`、`parent_discipline_id`（必须存在）、`name_zh`、`name_en`、`description`。

**v2 标签校验规则**：1~4 个唯一的一级门类必须都在受控词表内；固定二级标签必须存在且其父门类 ∈ `discipline_ids`。**缓冲区为最后兜底**：仅当前 13 个正式门类及二级标签完全无法归类时才单独使用，`discipline_ids` 含缓冲区时必须恰好为 `["buffer_emerging"]`（不得与正式门类混用，也不适用 `interdisciplinary` 的多门类要求），且 `subdiscipline_ids` 不得包含任何已有固定标签。缓冲区的 `subdiscipline_ids` **允许为空**（不要求创建新标签）；非空时标签须为未知 `snake_case`（`^[a-z][a-z0-9_]{1,79}$`）并保存为待人工审核的新标签；未知标签不得挂到正式门类下。新标签经人工审核后再进入固定词表，系统不自动晋级。

---

### 4.3 Keyword（关键词）

存于 `<public>/data/knowledge/keywords.json`（`KeywordRegistry`：`{schema_version, updated_at, keywords: {<canonical>: Keyword}}`）。

| 字段 | 类型 | 说明 |
|---|---|---|
| `keyword_id` | string | `"kw_" + 10 hex` |
| `canonical` | string | 规范化主词（即字典键） |
| `aliases` | list[string] | 已合并别名，不含 `canonical` 自身；全局不得与其他 canonical/alias 冲突 |
| `created_from_article_id` | string \| null | 首次出现文章 ID |
| `article_ids` | list[string] | 使用过该词（含别名并入）的文章 ID 列表 |

同义词合并：代码规范化与精确映射 → 代码找出 n-gram 相似近义候选 → Knowledge Updater LLM 提议 `keyword_merges` → 代码查重无冲突后并入 `aliases` 并更新 `article_ids`。

---

### 4.4 Article（已发布文章记录）与内嵌 Topic / Question / Option / Source

存于 `<public>/data/articles/<article_id>.json`；索引存 `index.json`。

`Article` 字段：

| 字段 | 类型 | 说明与约束 |
|---|---|---|
| `schema_version` | int | 常量 `1` |
| `article_id` | string | 代码生成，唯一 |
| `title` | string | 1~120 字符 |
| `slug` | string | `^[a-z0-9]+(?:-[a-z0-9]+)*$` |
| `summary` | string | 80~400 字 |
| `published_at` / `publish_date` | string | UTC 时间戳 / `YYYY-MM-DD` |
| `body_markdown` | string | 正文 Markdown（含原理、机制、案例、边界与 `[^src_xxx]` 引用标记，不含手打参考文献列表） |
| `topic` | `Topic` | 主题与探索属性（§4.5） |
| `discipline_ids` | list[string] | 1~4 个受控大类 ID |
| `subdiscipline_ids` | list[string] | 0~8 个二级基础标签 ID；固定标签父类 ∈ `discipline_ids`；未知 snake_case 标签仅当选择开放缓冲区时合法并标为待审 |
| `discipline_weights` | object[string, number] | 键集合 = `discipline_ids`，值 > 0 且和 = 1 |
| `keywords` | list[string] | 3~10 个 canonical 关键词 |
| `concept_ids` | list[string] | 1~20 个 Concept ID，均在注册表中 |
| `theory_ids` | list[string] | 0~8 个 Theory ID |
| `exploration_mode` | enum | 与 `topic.exploration_mode` 一致 |
| `sources` | list[`Source`] | 本文来源完整对象列表，`source_id` 唯一且数量 ≥ 最低来源数 |
| `foundational_source_ids` | list[string] | 基础来源子集 |
| `evidence_source_ids` | list[string] | 证据来源子集（与基础来源不相交） |
| `questions` | list[`Question`] | **长度 ∈ [4, 8]**（发布门禁再按 `settings.assessment` 校验具体上下限），`question_id` 唯一，`concept`/`mechanism`/`transfer` 三维均至少出现 1 次 |
| `teaching_spec` | `TeachingSpec` | 本篇教学难度参数快照（仅通用教学参数，不含个人作答隐私） |
| `learning_objectives` | list[string] | 3~5 条教学目标 |
| `html_path` / `url_path` | string | 代码生成 |
| `run_id` | string | 产生本文的 Run ID（用于跨仓对账） |

**`Question`（客观题，v1.1 新结构）**：

| 字段 | 类型 | 约束 |
|---|---|---|
| `question_id` | string | `^q[1-8]$`，本文内唯一 |
| `question_type` | enum | `single_choice` \| `multiple_choice`（与出题计划一致） |
| `dimension` | enum | `concept` \| `mechanism` \| `transfer`（与出题计划一致） |
| `question` | string | 题干，5~300 字 |
| `options` | list[`Option`] | 已按代码种子乱序；单选恰好 4 项，多选 4~5 项；`option_id` 唯一，规范化后 `text` 两两不同 |
| `correct_option_ids` | list[string] | 正确选项 `option_id` 列表：单选恰 1 个；多选 2~(N-1) 个（至少 1 个干扰项，全选必错） |
| `explanation` | string | 整题原理总结解析，20~500 字 |
| `objective_index` | int | 对应 `learning_objectives` 下标，0~4 |

**`Option`**：
- `option_id`：`"o1"` ~ `"o5"`（正则 `^o[1-5]$`）。
- `text`：选项文本（2~200 字）。
- `note`：选项解析（为什么对或为什么错，4~300 字），在折叠“答案与逐项解析”中展示。
- `misconception`：`string | null`——干扰项对应的**通用误区短语**（如 `"把信息熵等同于物理熵的混乱度直觉"`，≤ 120 字）；正确选项必须为 `null`；干扰项必须为非空字符串。当用户以 `sure` 正常作答错选该项时，代码将此字符串记入该学科画像的 `misconceptions`（是通用误区说明，不含任何用户输入隐私）。

`Source` 子对象（与 v1.0 一致）：
`source_id` (`src_`+12hex)、`title`（DOI 验证时由 Crossref 写入）、`url` (`^https?://`)、`doi`（`string|null`，`^10\.\d{4,9}/\S+$`）、`authors`（list[string]）、`published_year`（int|null，1500~2100）、`container_title`（string|null）、`source_category`（`foundational`|`evidence`）、`source_kind`（`textbook_course`|`encyclopedia_reference`|`institution_doc`|`journal_paper`|`preprint`|`dataset_report`|`web_article`）、`access_level`（`fulltext`|`abstract_and_metadata`|`landing_page`）、`verified_doi`（bool）、`url_reachable`（bool）、`http_status`（int|null）、`credibility_tier`（`high`|`medium`|`low`，代码规则判定）、`used_for`（string）、`retrieved_at`（UTC 时间）。

`ArticleIndex`：`{"schema_version": 1, "updated_at": "...", "articles": [ArticleSummary...]}`（`ArticleSummary` 不含 `body_markdown` 与 `sources`，含标题、摘要、标签权重、概念/关键词、`run_id` 等轻量索引字段——补充包含 `run_id` 便于对账）。

---

### 4.5 Topic 与 4.11 TopicCandidate

`Topic`（嵌入 `Article.topic`）：`topic_id`、`title`、`topic_description`（30~600 字）、`exploration_mode`、`primary_discipline_id`（=`discipline_ids[0]`）、`origin_candidate_id`、`selected_run_id`、`selection_score`（[0,1]）、`dedup_category`（已发布文章仅允许非排除类：`deepen`|`new_case`|`related_new`|`brand_new`，代码类型 `PublishedDedupCategory`）、`dedup_angle`（string）。

`TopicCandidate`（存公开 `<public>/data/exploration/candidates.json`）：
`candidate_id`、`run_id`、`created_at`、`title`、`topic_description`、`discipline_ids`（1~4）、`subdiscipline_ids`、`primary_discipline_id`、`keywords`（3~8）、`slug_hint`、`exploration_mode`（`interdisciplinary` 时学科数 ≥ 2）、`llm_scores`（object|null：`knowledge_value`, `interdisciplinary_value`, `novelty_value` ∈ [0,1] + `reasons`）、`scoring_features`（object|null）、`exploration_score`（number|null）、`dedup_verdict`（object|null：`category`, `overlapping_article_ids`, `reason`, `angle`, `status: "eligible"|"excluded"`）、`status`（`proposed`|`eligible`|`excluded`|`selected`|`expired`）。
（候选池由公开探索历史驱动，不含任何个人画像字段，故可安全放公开仓。）

---

### 4.6 Concept 与 4.7 Theory

`Concept`（存 `<public>/data/knowledge/concepts.json` 的 `concepts` 字典）：
- `concept_id`、`name`、`canonical_name`、`aliases`（list[string]，全局唯一不冲突）
- `description`（30~500 字，用于概念向量）、`discipline_ids`（1~4）
- `article_ids`（讲解过本文的客观文章 ID 列表）
- `deepening_notes`（`{article_id, note, added_at}`）
- `relations`：`{target_concept_id, relation_type, note, source_article_id, created_at}`；`relation_type` ∈ `requires_prerequisite`（本概念需要先修目标概念）/ `part_of` / `related_to` / `contrasts_with` / `applies_to`。LLM Delta 中的 `prerequisite_of`（A 是 B 的先修）由代码统一转换为在 B 上追加 `requires_prerequisite → A` 并做 DFS 无环检查。
- `first_seen_at` / `updated_at`

`Theory`（存 `<public>/data/knowledge/theories.json`）：`theory_id`、`name`、`canonical_name`、`description`、`related_concept_ids`、`article_ids`、`discipline_ids`、`created_at` / `updated_at`。

---

### 4.8 Source

定义见 §4.4 `Source`；研究阶段独立存于私有仓 `runtime/runs/<run_id>/artifacts/research_dossier.json`，发布时随 `Article.sources` 固化到公开仓。

---

### 4.9 Embedding（v1.2：FAISS + SQLite）

存公开 `<public>/data/embeddings/`：
- `manifest.json`（`EmbeddingManifest`，导出的 `embedding_manifest.schema.json`）：
  - `schema_version: 1`、`provider`、`model`、`dim`（int 1~8192）、`normalize: true`（常量）、`distance: "cosine"`（常量）
  - `backend: "faiss_sqlite"`（常量，v1.2 新增）、`format_version: 2`（常量，由 v1 升级为 2）、`revision`（int ≥ 0，每次 `upsert`/`remove`/`rebuild_faiss_from_sqlite` 递增，须与 SQLite `meta.revision` 相等）
  - `updated_at`（UTC ISO 时间）、`namespaces`：精确包含 4 个键 `article_title` / `article_summary` / `concept_description` / `topic_description`，每项为 `NamespaceStat {count: int ≥ 0, entity_type: str, faiss_file: "<namespace>.faiss"}`。
- `embeddings.sqlite`（持久事实源，二进制 SQLite 文件，不进 JSON Schema 导出）：
  - `meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)`：存 `provider/model/dim/revision/distance/format_version`。
  - `vectors(namespace, entity_id, entity_type, article_id, text_hash, faiss_id, dim, vector_blob, updated_at)`：主键 `(namespace, entity_id)`，`UNIQUE(namespace, faiss_id)`；`text_hash` 为规范化文本的 64 位 SHA256 hex；`vector_blob` 为 L2 归一化 float32 小端字节序列（长度 `4*dim`）；`entity_type` 与命名空间固定映射：`article_title`/`article_summary` → `article`，`concept_description` → `concept`，`topic_description` → `topic`。
- `<namespace>.faiss`（4 个二进制 FAISS 文件，各命名空间一份）：`IndexIDMap2(IndexFlatIP(dim))`，内部 `id` 等于 `vectors.faiss_id`。这些文件可随时从 `embeddings.sqlite` 重建；单文件损坏、丢失、`ntotal` 与 SQLite 计数不符或 `manifest.revision` 漂移时由代码自动重建并刷新 `manifest.json`。
- 对外检索返回结构 `SearchHit`（嵌于 `recall_packet.schema.json` 等）：`namespace`、`entity_type`、`entity_id`、`article_id`（string|null）、`score`（float，余弦相似度，round 6 位）、`text_hash`。

---

### 4.10 DomainProfile（用户领域理解能力画像 — 存私有仓）

存于**私有仓** `<private>/feedback/domain_profiles.json`（`DomainProfileStore`）。绝不写入公开仓。

完整实例示例（演示一次 `sure` 答对与一次 `unknown_unsolvable` 后的精确数值）：

```json
{
  "schema_version": 1,
  "updated_at": "2026-12-25T03:00:00Z",
  "is_system_inference": true,
  "prior": {"alpha": 2.0, "beta": 2.0},
  "profiles": {
    "math_natural_sciences": {
      "discipline_id": "math_natural_sciences",
      "updated_at": "2026-12-25T03:00:00Z",
      "dimensions": {
        "concept": {
          "alpha": 2.8, "beta": 2.0, "mean": 0.5833333333,
          "evidence_weight": 0.8, "confidence": 0.1379310345, "evidence_count": 1
        },
        "mechanism": {
          "alpha": 2.0, "beta": 2.4, "mean": 0.4545454545,
          "evidence_weight": 0.4, "confidence": 0.0740740741, "evidence_count": 1
        },
        "transfer": {
          "alpha": 2.0, "beta": 2.0, "mean": 0.5,
          "evidence_weight": 0.0, "confidence": 0.0, "evidence_count": 0
        }
      },
      "mean_overall": 0.5404040404,
      "confidence_overall": 0.1935483871,
      "misconceptions": [
        {"text": "把信息熵简单等同于日常混乱度", "count": 1, "last_source_article_id": "20261225-information-entropy", "last_question_id": "q2", "last_seen_at": "2026-12-25T03:00:00Z"}
      ],
      "knowledge_gaps": [
        {"topic_hint": "原理解释维度：看懂题干但暂时不会分析机制", "source_article_id": "20261225-information-entropy", "question_id": "q3", "recorded_at": "2026-12-25T03:00:00Z"}
      ],
      "response_signals": {
        "guessing_count": 1,
        "unreadable_count": 0,
        "recent_events": [
          {"confidence_state": "sure", "is_correct": true, "article_id": "20261225-information-entropy", "question_id": "q1", "at": "2026-12-25T03:00:00Z"},
          {"confidence_state": "guessing", "is_correct": true, "article_id": "20261225-information-entropy", "question_id": "q4", "at": "2026-12-25T03:00:00Z"},
          {"confidence_state": "unknown_unsolvable", "is_correct": null, "article_id": "20261225-information-entropy", "question_id": "q3", "at": "2026-12-25T03:00:00Z"}
        ]
      }
    }
  }
}
```

字段与不变量（代码每次重算并强校验）：
- `DimensionProfile`：`alpha > 0`、`beta > 0`；`mean = alpha/(alpha+beta)`；`evidence_weight = (alpha+beta) - (prior_alpha+prior_beta)`（≥ 0）；`confidence = evidence_weight / (evidence_weight + confidence_half_saturation)`（`[0,1)`）；`evidence_count` 为实际参与 α/β 更新的题次计数（`guessing` 与 `unknown_unreadable` 与跳过题不计入）。
- `mean_overall`：三维度按当前有效 `evidence_weight` 加权平均（若三维全 0 权重则取先验均值 0.5；上例 `(0.5833...×0.8 + 0.4545...×0.4) / 1.2 = 0.5404040404`）；`confidence_overall`：三维度 `evidence_weight` 之和代入 `W/(W + c_half)` 计算（上例 `W_total = 0.8+0.4=1.2`，`C_overall = 1.2/(1.2+5) = 0.1935483871`）。
- `misconceptions`：仅来自 `sure` 正常作答错选干扰项的 `misconception` 短语（代码去重合并、累计 `count`、更新最近来源），最多保留 20 条。通用误区文字，但仍只存私有仓。
- `knowledge_gaps`：来自 `unknown_unsolvable` 的轻量提示（最多 20 条），供 ZPD 组装先修桥接参考。
- `response_signals`：`guessing_count` 与 `unreadable_count` 为累计计数；`recent_events` 为最近 `recent_signal_window`（默认 20）条信号事件（用于精确计算近窗 `guessing_ratio` 与 `unreadable_ratio`）。`is_correct` 对无作答项为 `null`。

---

## 5. 关键过程实体

### 5.1 TeachingSpec 与 ZPDReport

`TeachingSpec`（六维整数 1~5）：`concept_intro_rate`、`prereq_explanation_depth`（1=先修解释最充分）、`derivation_depth`、`formalism_level`、`case_complexity`、`interdisciplinary_extension_depth`，加 `prerequisites_to_bridge`（`{name, why_needed, bridge_hint}`，≤12 条）、`intuition_anchors`（≤8）、`misconceptions_to_preempt`（通用误区短语，≤5）、`max_new_concepts`（3~10）、`profile_confidence_band`（`low`|`medium`|`high`）、`plain_language_emphasis`（bool，v1.1 新增：`unreadable_ratio` 偏高时由代码置 true 要求更直白表达）。

`ZPDReport`（LLM 输出）：`in_zpd: bool`、`rationale: string`、`prerequisites_mastered: list[string]`、`prerequisites_to_bridge`、`intuition_anchors`、`scaffold_suggestions: list[string]`、`new_concept_budget: int(1~10)`、`teaching_dimensions`（六维 1~5 整数）。代码叠加冷启动/低置信度上限和 `plain_language_emphasis` 规则后封装为 `TeachingSpec`。

### 5.2 KnowledgeDelta（知识更新提议）

- `covered_topic_statement`（30~200 字）
- `new_concepts`（≤10：`name, description, discipline_ids, aliases, suggested_prerequisite_names`）
- `concept_mappings`（`{mentioned_name, existing_concept_id}`，ID 代码验证）
- `deepened_concepts`（`{concept_id, note}`）
- `covered_theories`（≤6：`name, description, discipline_ids, related_concept_names`）
- `new_relations`（≤20：`subject_concept_name, relation_type: prerequisite_of|part_of|related_to|contrasts_with|applies_to, object_concept_name, rationale`）
- `keyword_merges`（`{alias_keyword, canonical_keyword}`）
- `future_exploration_leads`（2~4 条延伸线索字符串）

### 5.3 ReviewReport

（以下字段名以 Phase 4 代码 `schemas/workflow.py` 为准确认实现）
- `verdict`：`pass | revise | fail`
- `checks`：`ReviewChecks` 固定 12 个布尔字段（任一 `False` 触发 `enforce_review_overrides` 强制 `verdict="revise"`）
- `issues`：`ReviewIssue` 列表（`severity` 含 `critical`、`category`、`description`、`suggestion`），任一 `critical` 强制 `revise`
- `literature_review_tendency`：`none | mild | strong`（`strong` 强制 `revise`）
- `questions_alignment`：list[`QuestionAlignment{question_id, aligned: bool, comment}`]——代码检查所有预期 `question_id` 均存在且 `aligned=True`，否则强制 `revise`
- `code_override_reason`（代码强制降级时写入的覆盖原因，普通通过为 null）

### 5.4 反馈相关 Schema（`FeedbackSubmission` / `FeedbackRecord` / 预生成讲解视图）

**`FeedbackSubmission`**（用户从网页下载或 CLI 构造的输入文件，`format_version: 1`）：
- `format_version`：整数常量 `1`
- `article_id`：string（必须存在）
- `exported_at`：string（UTC ISO 时间，可选/仅参考，不参与幂等 hash）
- `difficulty_ratings`（可选，`DifficultyRatings | null`）：`{knowledge_difficulty: int 1..5, language_difficulty: int 1..5}`。1 表示最容易/已有基础（语言：非常直白），5 表示最难/几乎无背景（语言：非常晦涩）；出现时两项都必须提供，落库后按学科覆盖权重驱动私有 `LearnerContext.difficulty_calibration`（EWMA step：overall=0.35，per-discipline=0.35×clamp(coverage_weight,0.25,1.0)），不改变 DomainProfile 的掌握度。
- `responses`：list，1~N 项（可以只提交部分题目的反馈，未出现在 `responses` 里的题视同未作答不处理；同一 `question_id` 不重复），每项：
  - `question_id`：`^q[1-8]$`
  - `confidence_state`：`sure` | `guessing` | `unknown_unreadable` | `unknown_unsolvable`
  - `selected_option_ids`：list[string]（`^o[1-5]$`，不重复；必须属于该题 `options` 的 ID 集合；若 `question_type == single_choice` 则 `len <= 1`——超过 1 个时代码直接拒绝该文件并给出清晰错误，防止导入文件被改坏）
  - **注意**：模型 `extra="forbid"`，文件里若夹带 `is_correct`、`score`、`quality_score` 等字段会因未知字段被 Pydantic 直接拒绝导入！（比静默忽略更强硬、更安全。）

**`FeedbackRecord`**（代码判分后存私有仓 `feedback/records/<feedback_id>.json`）：
- `feedback_id`（不含时间戳内容哈希）、`article_id`、`received_at`（代码 UTC 时间）、`source`（`web_export` | `cli`）
- `results`：list[`FeedbackItemResult`]，每项：
  - `question_id`、`dimension`（`concept`/`mechanism`/`transfer`）
  - `confidence_state`、`selected_option_ids`（原始勾选快照）
  - `effective_selected_option_ids`（`unknown_*` 清空后的有效选项）
  - `is_correct`（bool | null）
  - `weight_applied`（number ≥ 0，按学科分摊后实际加到该画像的总权重，审计用；若多学科分摊则在 `per_discipline_weights` 记录明细，字段 `per_discipline_weights: object[string, number]`）
  - `applied_to_profile`（bool：是否改了 α/β）
  - `skipped_reason`（string | null：如 `"unanswered_sure"`, `"guessing_zero_weight"`, `"unreadable_question_zero_mastery_weight"`）
- `profile_updated`：bool
- `difficulty_ratings`（可选，`DifficultyRatings | null`，默认 null）：本次完整自评
- `learner_profile_updated`：bool（默认 false；本次是否原子更新了私有 `profile/learner_context.json` 的难度校准）

**`LearnerContext`**（私有仓 `profile/learner_context.json`，导出为 `schemas/learner_context.schema.json`；不是 Frontend 输入，也绝不进入公开仓）：
- `schema_version: 1`、`profile_kind: "normalized_learner_context"`、`is_system_inference: false`、`updated_at`、`source_profile`、`source_sha256`（64位小写 hex）、`output_language`
- `learning_preferences: list[LearnerPreference]` ≤12：`{id, guidance(1..240), confidence: high|medium|low}`；仅受控 id 映射为运行时短指令，不携带原始证据列表
- `prior_knowledge: list[PriorKnowledgeHypothesis]` ≤12：`{id, summary(1..400), use(1..280), confidence, disciplines, subdisciplines}`；由人工 `prior_knowledge_hypotheses` 的 `claim`/`possible_use` 与 taxonomy refs 规范化，非系统推断
- `interest_anchors: list[InterestAnchor]` ≤12：`{domain, confidence: "well_attested", disciplines}`；只接收 `interest_anchors.well_attested`
- `difficulty_calibration`：`{overall: CalibrationBucket, by_discipline: {<discipline_id>: CalibrationBucket}}`；`CalibrationBucket = {knowledge: DifficultyAxis|null, language: DifficultyAxis|null, sample_count>=0, last_rated_at: string|null}`，`DifficultyAxis = {mean:1..5, sample_count>=1}`。只供教学提示与后续撰写难度校准，不参与选题/打掌握度分。
- 原始 `profile/learner_profile.json`（人工整理真实资料）保留在私有仓作 provenance，不作为 prompt 直接读取；`scripts/derive_learner_context.py` 可重复派生而不丢已有校准（`--reset-calibration` 才清空）。`learner_prompt_context()` 只向 ZPD/Writer 投影与当前候选学科相关的 qualitative 字段和聚合难度提示；`feedback/update.py` 在有完整 `difficulty_ratings` 时更新校准并写 `learner_profile_updated=true`。

**错题/作答讲解呈现（v1.2：纯代码视图，非 LLM Schema、不落盘画像）**：
- 原 `MistakeExplanation` LLM 输出 Schema 已取消。所有讲解素材在出题阶段随 `Article.questions` 一次性生成并公开存储：`Option.note`（4~300 字选项解析）、`Option.misconception`（干扰项通用误区 ≤120 字，正确项为 null）、`Question.explanation`（20~500 字整题原理总结）。
- 反馈提交后（或用户显式查看解析时），`feedback/explain.py` 的 `build_pre_generated_review(article, record_or_results=None)` 纯代码返回 `list[QuestionReviewBundle]`（传入 `FeedbackRecord` / 结果列表时只返回被作答题目；传 `None` 返回全篇所有题目的解析）：
  - 每题一个 `QuestionReviewBundle`：`question_id`、`question`、`question_type`、`dimension`、`confidence_state`（string|null）、`is_correct`（bool|null）、`selected_option_ids`（有效选项）、`correct_option_ids`、`correct_option_texts`、`options: list[OptionReview]`（每项 `{option_id, text, note, is_correct_option, user_selected, misconception}`）、`explanation`（整题预生成解析）、`wrong_choice_notes`（用户错选选项的解析汇总）、`misconceptions_hit`（用户错选命中的通用误区短语列表）、`explanation_source`（固定 `"pre_generated_at_question_time"`）；
  - **零 LLM 调用、不回写 `DomainProfile`、不含额外 Token 成本**。

### 5.4b Phase 3 新增其他已导出 Schema（代码为准）

- `QuestionPlanItem`（嵌于出题计划）：`question_id`（`q1`~`q8`）、`question_type`、`dimension`。
- `DraftOption` / `DraftQuestion`：Writer LLM 输出草稿结构；代码经 `finalize_draft_question` 校验 `question_type`/`dimension` 与 `question_plan` 一致、重写 `option_id` 为 `o1..oN`、按 `article_id:question_id` SHA256 种子确定性乱序 `options`（`option_id` 不变），产出正式 `Question`。
- `KnowledgeDelta.additional_subdiscipline_ids` 可省略，默认 `[]`。成文复核最多提议 8 个遗漏的固定二级标签，归档时只保留实际追加项。
- `KnowledgeDelta` 子模型：`NewConceptProposal`（`name`, `description` 30~500 字, `aliases`, `discipline_ids`, `suggested_prerequisite_names`）、`ConceptMapping`（`mentioned_name`, `existing_concept_id`）、`DeepenedConcept`（`concept_id`, `note`）、`TheoryProposal`、`RelationProposal`（`relation_type`（枚举 `ProposalRelationType`）含 `prerequisite_of`，由代码转方向）、`KeywordMergeProposal`（`alias_keyword`, `canonical_keyword`）。`KnowledgeDelta.future_exploration_leads` 长度 2~4，`covered_topic_statement` 30~200 字。
- `EmbeddingManifest` / `RecallPacket` / `TopicCandidatePool` / `ExplorationState` / `TeachingSpec` / `ZPDReport`：均已在 `schemas/` 目录导出对应 `*.schema.json` 并通过 `Draft202012Validator.check_schema` 与实例校验测试。

### 5.5 RunState 与 BudgetLedger

`RunState`（存私有仓 `runtime/runs/<run_id>/state.json`）：
- `run_id`、`status`（6 态枚举）、`dry_run`、`live_llm`、`target_date`
- `created_at` / `started_at` / `finished_at`、`current_stage`
- `replan_count`（≤1）、`revision_count`（≤4）、`selected_candidate_id` / `selected_article_id`
- `stages`：`{<stage_key>: {status, attempts, started_at, finished_at, input_hash, artifact_paths, error}}`（`artifact_paths` 相对私有仓路径，不含公开仓之外的绝对敏感路径泄露给公开日志）
- `budget`（`BudgetLedger`）：`llm_calls_by_stage`, `total_llm_calls`, `total_input_tokens`, `total_output_tokens`, `total_tokens`, `estimated_cost_usd`, `embedding_calls`, `search_queries_used`, `pages_fetched`, `limits`
- `git_status`（公开仓）：`{committed, commit_hash, pushed, error}`
- `private_git_status`（私有仓）：`{committed, commit_hash, pushed, error}`
- `reconciled`：bool（对账恢复补偿标记）
- `error_summary`（代码生成脱敏摘要，不含用户作答或密钥）


### 5.6 Phase 4 新增 10 个已导出工作流 Schema（合计 32 个 `schemas/*.schema.json`）

全部定义于 `schemas/workflow.py`（`DraftArticle` 亦在此模块而非 `article.py`；`DraftQuestion`/`DraftOption` 在 `schemas/article.py`），并已在 `schemas/export.py` 注册导出：

1. `ExplorationHints`（`exploration_hints.schema.json`）：探索方向建议与学科/mode 线索、避开方向。
2. `CandidateBatch`（`candidate_batch.schema.json`）：原始候选批次（`RawCandidateItem` 列表）。
3. `CandidateValueBatch`（`candidate_value_batch.schema.json`）：价值评估批次（`knowledge_value` / `interdisciplinary_value` / `novelty_value` 0~1 + 理由）。
4. `DedupDecisionBatch`（`dedup_decision_batch.schema.json`）：判重决策批次（5 类 `category`、`overlapping_article_ids`、`reason`、`angle`）。
5. `LearningPlan`（`learning_plan.schema.json`）：学习目标（3~5 个）、核心问题、`core_thesis`、`research_focus`。
6. `ResearchPlan`（`research_plan.schema.json`）：检索查询（前段基础、后段证据）、基础/证据焦点、优先权威域名、`seed_urls`。
7. `ResearchDossier`（`research_dossier.schema.json`）：机制/因果链/事实/数据点/争议/边界/误区/类比（`SourcedPoint` 等携带 `source_ids`）及基础/证据 `source_ids` 分组。
8. `PlanAmendment`（`plan_amendment.schema.json`）：研究后若审稿要求修订而初始计划尚未按证据校准，Writer 通过独立的小型结构化输出一次性替换 `learning_plan: LearningPlan` 与 `teaching_spec: TeachingSpec`（不夹带全文/题组，降低长 JSON 输出风险）；代码仅在 `selection_plan.json` 的 `plan_evidence_calibrated` 未置位时调用一次，写入后后续 Reviewer、硬门禁与修订使用新计划。
9. `DraftArticle`（`draft_article.schema.json`）：标题（1~120 字）、摘要（80~400 字）、`body_markdown`（内联 `[^src_...]` 引用）、`core_concept_names`（1~12 个）、`questions: list[DraftQuestion]`（4~8 题）；另有两个可选修正案字段 `revised_learning_plan: LearningPlan | null` 与 `revised_teaching_spec: TeachingSpec | null`（默认省略）。当研究证据要求改写核心论点、学习目标、核心问题或教学规格时，Writer 输出完整的替换对象；代码在进入 Reviewer 前把它们写回 `selection_plan.json` 的 `learning_plan` / `teaching_spec`，并按新版本审核与成文；普通稿件无需填写。
10. `ReviewReport`（`review_report.schema.json`）：见 §5.3（12 项 `checks` + `issues` + `literature_review_tendency` + `questions_alignment` + `code_override_reason`）。

另：`schemas/settings.schema.json` 已随 Phase 4 `ResearchSettings` 新增 `max_run_search_queries`（默认 24）、`max_run_pages_fetched`（默认 45）和 `LLMStageOverride.max_output_tokens` 同步更新。

---

## 6. JSON Schema 初稿（Draft 2020-12 核心示例）

> **v1.2 提示**：本节保留 Phase 1 设计期的手写 JSON Schema 节选用于说明字段结构；**权威、机器可执行且与代码严格同步的 Schema 文件位于仓库根 `schemas/*.schema.json`（当前 33 个）**，由 `cognitive-engine export-schemas --output-dir schemas` 直接从 Pydantic v2 模型生成，测试同时用 Pydantic 与 `jsonschema` `Draft202012Validator` 双向验证真实实例。

### 6.1 Article JSON Schema（含客观题 Option / Question 定义）

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://cognitive-evolution-engine.local/schemas/article.schema.json",
  "title": "Article",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "schema_version", "article_id", "title", "slug", "summary", "published_at",
    "publish_date", "body_markdown", "topic", "discipline_ids", "subdiscipline_ids",
    "discipline_weights", "keywords", "concept_ids", "theory_ids", "exploration_mode",
    "sources", "foundational_source_ids", "evidence_source_ids", "questions",
    "teaching_spec", "learning_objectives", "html_path", "url_path", "run_id"
  ],
  "properties": {
    "schema_version": {"type": "integer", "const": 1},
    "article_id": {"type": "string", "pattern": "^\\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$"},
    "title": {"type": "string", "minLength": 1, "maxLength": 120},
    "slug": {"type": "string", "pattern": "^[a-z0-9]+(?:-[a-z0-9]+)*$", "maxLength": 64},
    "summary": {"type": "string", "minLength": 80, "maxLength": 400},
    "published_at": {"type": "string", "format": "date-time"},
    "publish_date": {"type": "string", "pattern": "^\\d{4}-\\d{2}-\\d{2}$"},
    "body_markdown": {"type": "string", "minLength": 500},
    "topic": {"$ref": "#/$defs/Topic"},
    "discipline_ids": {
      "type": "array",
      "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]{1,63}$"},
      "minItems": 1, "maxItems": 4, "uniqueItems": true
    },
    "subdiscipline_ids": {
      "type": "array",
      "items": {"type": "string"},
      "maxItems": 8, "uniqueItems": true
    },
    "discipline_weights": {
      "type": "object", "minProperties": 1, "maxProperties": 4,
      "additionalProperties": {"type": "number", "exclusiveMinimum": 0, "maximum": 1}
    },
    "keywords": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 10, "uniqueItems": true},
    "concept_ids": {"type": "array", "items": {"type": "string", "pattern": "^cpt_[0-9a-f]{12}$"}, "minItems": 1, "maxItems": 20, "uniqueItems": true},
    "theory_ids": {"type": "array", "items": {"type": "string", "pattern": "^thy_[0-9a-f]{12}$"}, "maxItems": 8, "uniqueItems": true},
    "exploration_mode": {"$ref": "#/$defs/ExplorationMode"},
    "sources": {"type": "array", "items": {"$ref": "#/$defs/Source"}, "minItems": 1},
    "foundational_source_ids": {"type": "array", "items": {"type": "string", "pattern": "^src_[0-9a-f]{12}$"}, "uniqueItems": true},
    "evidence_source_ids": {"type": "array", "items": {"type": "string", "pattern": "^src_[0-9a-f]{12}$"}, "uniqueItems": true},
    "questions": {
      "type": "array",
      "minItems": 4,
      "maxItems": 8,
      "items": {"$ref": "#/$defs/Question"}
    },
    "teaching_spec": {"$ref": "#/$defs/TeachingSpec"},
    "learning_objectives": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 5},
    "html_path": {"type": "string", "pattern": "^articles/[A-Za-z0-9_-]+/index\\.html$"},
    "url_path": {"type": "string", "minLength": 1},
    "run_id": {"type": "string", "pattern": "^\\d{8}T\\d{6}Z-[0-9a-f]{6}$"}
  },
  "$defs": {
    "ExplorationMode": {"type": "string", "enum": ["deepening", "adjacent", "interdisciplinary", "frontier"]},
    "AbilityDimension": {"type": "string", "enum": ["concept", "mechanism", "transfer"]},
    "Topic": {
      "type": "object",
      "additionalProperties": false,
      "required": ["topic_id", "title", "topic_description", "exploration_mode", "primary_discipline_id", "origin_candidate_id", "selected_run_id", "selection_score", "dedup_category", "dedup_angle"],
      "properties": {
        "topic_id": {"type": "string", "pattern": "^cand_[0-9a-f]{12}$"},
        "title": {"type": "string", "minLength": 2, "maxLength": 120},
        "topic_description": {"type": "string", "minLength": 30, "maxLength": 600},
        "exploration_mode": {"$ref": "#/$defs/ExplorationMode"},
        "primary_discipline_id": {"type": "string"},
        "origin_candidate_id": {"type": "string", "pattern": "^cand_[0-9a-f]{12}$"},
        "selected_run_id": {"type": "string"},
        "selection_score": {"type": "number", "minimum": 0, "maximum": 1},
        "dedup_category": {"type": "string", "enum": ["deepen", "new_case", "related_new", "brand_new"]},
        "dedup_angle": {"type": "string"}
      }
    },
    "Source": {
      "type": "object",
      "additionalProperties": false,
      "required": ["source_id", "title", "url", "doi", "authors", "published_year", "container_title", "source_category", "source_kind", "access_level", "verified_doi", "url_reachable", "http_status", "credibility_tier", "used_for", "retrieved_at"],
      "properties": {
        "source_id": {"type": "string", "pattern": "^src_[0-9a-f]{12}$"},
        "title": {"type": "string", "minLength": 1},
        "url": {"type": "string", "pattern": "^https?://"},
        "doi": {"type": ["string", "null"], "pattern": "^10\\.\\d{4,9}/\\S+$"},
        "authors": {"type": "array", "items": {"type": "string"}},
        "published_year": {"type": ["integer", "null"], "minimum": 1500, "maximum": 2100},
        "container_title": {"type": ["string", "null"]},
        "source_category": {"type": "string", "enum": ["foundational", "evidence"]},
        "source_kind": {"type": "string", "enum": ["textbook_course", "encyclopedia_reference", "institution_doc", "journal_paper", "preprint", "dataset_report", "web_article"]},
        "access_level": {"type": "string", "enum": ["fulltext", "abstract_and_metadata", "landing_page"]},
        "verified_doi": {"type": "boolean"},
        "url_reachable": {"type": "boolean"},
        "http_status": {"type": ["integer", "null"], "minimum": 100, "maximum": 599},
        "credibility_tier": {"type": "string", "enum": ["high", "medium", "low"]},
        "used_for": {"type": "string", "minLength": 4},
        "retrieved_at": {"type": "string", "format": "date-time"}
      }
    },
    "Option": {
      "type": "object",
      "additionalProperties": false,
      "required": ["option_id", "text", "note", "misconception"],
      "properties": {
        "option_id": {"type": "string", "pattern": "^o[1-5]$"},
        "text": {"type": "string", "minLength": 2, "maxLength": 200},
        "note": {"type": "string", "minLength": 4, "maxLength": 300},
        "misconception": {"type": ["string", "null"], "maxLength": 120}
      }
    },
    "Question": {
      "type": "object",
      "additionalProperties": false,
      "required": ["question_id", "question_type", "dimension", "question", "options", "correct_option_ids", "explanation", "objective_index"],
      "properties": {
        "question_id": {"type": "string", "pattern": "^q[1-8]$"},
        "question_type": {"type": "string", "enum": ["single_choice", "multiple_choice"]},
        "dimension": {"$ref": "#/$defs/AbilityDimension"},
        "question": {"type": "string", "minLength": 5, "maxLength": 300},
        "options": {"type": "array", "minItems": 4, "maxItems": 5, "items": {"$ref": "#/$defs/Option"}},
        "correct_option_ids": {"type": "array", "minItems": 1, "maxItems": 4, "uniqueItems": true, "items": {"type": "string", "pattern": "^o[1-5]$"}},
        "explanation": {"type": "string", "minLength": 20, "maxLength": 500},
        "objective_index": {"type": "integer", "minimum": 0, "maximum": 4}
      }
    },
    "BridgePrereq": {
      "type": "object",
      "additionalProperties": false,
      "required": ["name", "why_needed", "bridge_hint"],
      "properties": {
        "name": {"type": "string", "minLength": 1},
        "why_needed": {"type": "string", "minLength": 2},
        "bridge_hint": {"type": "string", "minLength": 2, "maxLength": 300}
      }
    },
    "TeachingSpec": {
      "type": "object",
      "additionalProperties": false,
      "required": [
        "concept_intro_rate", "prereq_explanation_depth", "derivation_depth",
        "formalism_level", "case_complexity", "interdisciplinary_extension_depth",
        "prerequisites_to_bridge", "intuition_anchors", "misconceptions_to_preempt",
        "max_new_concepts", "profile_confidence_band", "plain_language_emphasis"
      ],
      "properties": {
        "concept_intro_rate": {"type": "integer", "minimum": 1, "maximum": 5},
        "prereq_explanation_depth": {"type": "integer", "minimum": 1, "maximum": 5},
        "derivation_depth": {"type": "integer", "minimum": 1, "maximum": 5},
        "formalism_level": {"type": "integer", "minimum": 1, "maximum": 5},
        "case_complexity": {"type": "integer", "minimum": 1, "maximum": 5},
        "interdisciplinary_extension_depth": {"type": "integer", "minimum": 1, "maximum": 5},
        "prerequisites_to_bridge": {"type": "array", "items": {"$ref": "#/$defs/BridgePrereq"}, "maxItems": 12},
        "intuition_anchors": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
        "misconceptions_to_preempt": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
        "max_new_concepts": {"type": "integer", "minimum": 3, "maximum": 10},
        "profile_confidence_band": {"type": "string", "enum": ["low", "medium", "high"]},
        "plain_language_emphasis": {"type": "boolean"}
      }
    }
  }
}
```

**代码补充跨字段约束**：
- `discipline_weights` 键集 = `discipline_ids` 且值之和 = 1（±1e-6）；小类父类 ∈ `discipline_ids`。
- `question_id` 在本文唯一且集合等于 `q1..qN`（连续编号）；`concept`、`mechanism`、`transfer` 三个维度都至少出现 1 次；`question_type` 与出题计划一致。
- 单选题：`len(options) == 4` 且 `len(correct_option_ids) == 1`；多选题：`len(correct_option_ids)` 在 `[2, len(options)-1]`。
- `correct_option_ids` ⊆ `{opt.option_id}`；正确选项的 `misconception` 为 `null`；干扰项的 `misconception` 为非空字符串；选项规范化 `text` 两两不重复。
- `objective_index` < `len(learning_objectives)`。
- `foundational_source_ids` 与 `evidence_source_ids` 不相交且并集等于 `sources` 的 ID 集；所有来源 `verified_doi or url_reachable` 为 true；正文 `[^src_...]` 引用均在 `sources` 中。

### 6.2 DomainProfileStore JSON Schema（存私有仓）

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://cognitive-evolution-engine.local/schemas/domain_profiles.schema.json",
  "title": "DomainProfileStore",
  "type": "object",
  "additionalProperties": false,
  "required": ["schema_version", "updated_at", "is_system_inference", "prior", "profiles"],
  "properties": {
    "schema_version": {"type": "integer", "const": 1},
    "updated_at": {"type": "string", "format": "date-time"},
    "is_system_inference": {"type": "boolean", "const": true},
    "prior": {
      "type": "object", "additionalProperties": false,
      "required": ["alpha", "beta"],
      "properties": {
        "alpha": {"type": "number", "exclusiveMinimum": 0},
        "beta": {"type": "number", "exclusiveMinimum": 0}
      }
    },
    "profiles": {
      "type": "object",
      "additionalProperties": {"$ref": "#/$defs/DomainProfile"}
    }
  },
  "$defs": {
    "DimensionProfile": {
      "type": "object", "additionalProperties": false,
      "required": ["alpha", "beta", "mean", "evidence_weight", "confidence", "evidence_count"],
      "properties": {
        "alpha": {"type": "number", "exclusiveMinimum": 0},
        "beta": {"type": "number", "exclusiveMinimum": 0},
        "mean": {"type": "number", "minimum": 0, "maximum": 1},
        "evidence_weight": {"type": "number", "minimum": 0},
        "confidence": {"type": "number", "minimum": 0, "exclusiveMaximum": 1},
        "evidence_count": {"type": "integer", "minimum": 0}
      }
    },
    "MisconceptionEntry": {
      "type": "object", "additionalProperties": false,
      "required": ["text", "count", "last_source_article_id", "last_question_id", "last_seen_at"],
      "properties": {
        "text": {"type": "string", "minLength": 1, "maxLength": 120},
        "count": {"type": "integer", "minimum": 1},
        "last_source_article_id": {"type": "string"},
        "last_question_id": {"type": "string"},
        "last_seen_at": {"type": "string", "format": "date-time"}
      }
    },
    "KnowledgeGapEntry": {
      "type": "object", "additionalProperties": false,
      "required": ["topic_hint", "source_article_id", "question_id", "recorded_at"],
      "properties": {
        "topic_hint": {"type": "string", "maxLength": 120},
        "source_article_id": {"type": "string"},
        "question_id": {"type": "string"},
        "recorded_at": {"type": "string", "format": "date-time"}
      }
    },
    "SignalEvent": {
      "type": "object", "additionalProperties": false,
      "required": ["confidence_state", "is_correct", "article_id", "question_id", "at"],
      "properties": {
        "confidence_state": {"type": "string", "enum": ["sure", "guessing", "unknown_unreadable", "unknown_unsolvable"]},
        "is_correct": {"type": ["boolean", "null"]},
        "article_id": {"type": "string"},
        "question_id": {"type": "string"},
        "at": {"type": "string", "format": "date-time"}
      }
    },
    "DomainProfile": {
      "type": "object", "additionalProperties": false,
      "required": ["discipline_id", "updated_at", "dimensions", "mean_overall", "confidence_overall", "misconceptions", "knowledge_gaps", "response_signals"],
      "properties": {
        "discipline_id": {"type": "string", "pattern": "^[a-z][a-z0-9_]{1,63}$"},
        "updated_at": {"type": "string", "format": "date-time"},
        "dimensions": {
          "type": "object", "additionalProperties": false,
          "required": ["concept", "mechanism", "transfer"],
          "properties": {
            "concept": {"$ref": "#/$defs/DimensionProfile"},
            "mechanism": {"$ref": "#/$defs/DimensionProfile"},
            "transfer": {"$ref": "#/$defs/DimensionProfile"}
          }
        },
        "mean_overall": {"type": "number", "minimum": 0, "maximum": 1},
        "confidence_overall": {"type": "number", "minimum": 0, "exclusiveMaximum": 1},
        "misconceptions": {"type": "array", "maxItems": 20, "items": {"$ref": "#/$defs/MisconceptionEntry"}},
        "knowledge_gaps": {"type": "array", "maxItems": 20, "items": {"$ref": "#/$defs/KnowledgeGapEntry"}},
        "response_signals": {
          "type": "object", "additionalProperties": false,
          "required": ["guessing_count", "unreadable_count", "recent_events"],
          "properties": {
            "guessing_count": {"type": "integer", "minimum": 0},
            "unreadable_count": {"type": "integer", "minimum": 0},
            "recent_events": {"type": "array", "maxItems": 20, "items": {"$ref": "#/$defs/SignalEvent"}}
          }
        }
      }
    }
  }
}
```

### 6.3 TopicCandidate JSON Schema

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://cognitive-evolution-engine.local/schemas/topic_candidate.schema.json",
  "title": "TopicCandidate",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "candidate_id", "run_id", "created_at", "title", "topic_description",
    "discipline_ids", "subdiscipline_ids", "primary_discipline_id", "keywords",
    "slug_hint", "exploration_mode", "llm_scores", "scoring_features",
    "exploration_score", "dedup_verdict", "status"
  ],
  "properties": {
    "candidate_id": {"type": "string", "pattern": "^cand_[0-9a-f]{12}$"},
    "run_id": {"type": "string", "pattern": "^\\d{8}T\\d{6}Z-[0-9a-f]{6}$"},
    "created_at": {"type": "string", "format": "date-time"},
    "title": {"type": "string", "minLength": 2, "maxLength": 120},
    "topic_description": {"type": "string", "minLength": 30, "maxLength": 600},
    "discipline_ids": {
      "type": "array",
      "items": {"type": "string", "pattern": "^[a-z][a-z0-9_]{1,63}$"},
      "minItems": 1, "maxItems": 4, "uniqueItems": true
    },
    "subdiscipline_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 8, "uniqueItems": true},
    "primary_discipline_id": {"type": "string", "pattern": "^[a-z][a-z0-9_]{1,63}$"},
    "keywords": {"type": "array", "items": {"type": "string"}, "minItems": 3, "maxItems": 8, "uniqueItems": true},
    "slug_hint": {"type": "string", "pattern": "^[a-z0-9-]*$"},
    "exploration_mode": {"type": "string", "enum": ["deepening", "adjacent", "interdisciplinary", "frontier"]},
    "llm_scores": {
      "oneOf": [
        {"type": "null"},
        {
          "type": "object", "additionalProperties": false,
          "required": ["knowledge_value", "interdisciplinary_value", "novelty_value", "reasons"],
          "properties": {
            "knowledge_value": {"type": "number", "minimum": 0, "maximum": 1},
            "interdisciplinary_value": {"type": "number", "minimum": 0, "maximum": 1},
            "novelty_value": {"type": "number", "minimum": 0, "maximum": 1},
            "reasons": {"type": "string", "maxLength": 500}
          }
        }
      ]
    },
    "scoring_features": {"type": ["object", "null"]},
    "exploration_score": {"type": ["number", "null"], "minimum": 0, "maximum": 1},
    "dedup_verdict": {
      "oneOf": [
        {"type": "null"},
        {
          "type": "object", "additionalProperties": false,
          "required": ["category", "overlapping_article_ids", "reason", "angle", "status"],
          "properties": {
            "category": {"type": "string", "enum": ["fully_covered", "deepen", "new_case", "related_new", "brand_new"]},
            "overlapping_article_ids": {"type": "array", "items": {"type": "string"}},
            "reason": {"type": "string"},
            "angle": {"type": "string"},
            "status": {"type": "string", "enum": ["eligible", "excluded"]}
          }
        }
      ]
    },
    "status": {"type": "string", "enum": ["proposed", "eligible", "excluded", "selected", "expired"]}
  }
}
```

### 6.4 FeedbackSubmission JSON Schema（网页导出 → CLI 导入文件）

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "$id": "https://cognitive-evolution-engine.local/schemas/feedback_submission.schema.json",
  "title": "FeedbackSubmission",
  "type": "object",
  "additionalProperties": false,
  "required": ["format_version", "article_id", "exported_at", "responses"],
  "properties": {
    "format_version": {"type": "integer", "const": 1},
    "article_id": {"type": "string", "pattern": "^\\d{8}-[a-z0-9]+(?:-[a-z0-9]+)*$"},
    "exported_at": {"type": "string", "format": "date-time"},
    "responses": {
      "type": "array",
      "minItems": 1,
      "maxItems": 8,
      "items": {
        "type": "object",
        "additionalProperties": false,
        "required": ["question_id", "confidence_state", "selected_option_ids"],
        "properties": {
          "question_id": {"type": "string", "pattern": "^q[1-8]$"},
          "confidence_state": {
            "type": "string",
            "enum": ["sure", "guessing", "unknown_unreadable", "unknown_unsolvable"]
          },
          "selected_option_ids": {
            "type": "array",
            "maxItems": 5,
            "uniqueItems": true,
            "items": {"type": "string", "pattern": "^o[1-5]$"}
          }
        }
      }
    },
    "difficulty_ratings": {
      "type": ["object", "null"],
      "additionalProperties": false,
      "required": ["knowledge_difficulty", "language_difficulty"],
      "properties": {
        "knowledge_difficulty": {"type": "integer", "minimum": 1, "maximum": 5},
        "language_difficulty": {"type": "integer", "minimum": 1, "maximum": 5}
      }
    }
  }
}
```

---

## 7. Schema 一致性不变量与测试清单（Phase 3/4 落实）

1. `Article` 发布前必须通过 `article.schema.json` 及 §6.1 全部代码跨字段约束（含三维覆盖、单/多选选项数与正确项数、干扰项误区字段、无伪造引用）。
2. `DomainProfileStore` 数值派生字段（`mean`、`evidence_weight`、`confidence`）由代码每次重算，与公式误差 < 1e-9；`response_signals.recent_events` 长度 ≤ `recent_signal_window`。
3. **防蒙与幂等不变量**：
   - `confidence_state == "guessing"` 时，`applied_to_profile` 必为 `false` 且该条对 `alpha`、`beta` 的增量必为 0；
   - `confidence_state == "unknown_unreadable"` 时，对 `alpha`、`beta` 的增量必为 0，`is_correct` 必为 `null`；
   - `confidence_state == "sure"` 且 `effective_selected_option_ids` 为空时，`applied_to_profile` 为 `false`；
   - 相同 `(article_id, responses)` 内容哈希的提交重复导入，第二次起画像哈希保持不变。
4. `FeedbackSubmission` 拒绝任何未知字段（尤其禁止夹带 `is_correct` 或分数）；单选题若 `selected_option_ids` 长度 > 1 直接拒绝导入；`responses` 内 `question_id` 不可重复（代码校验 `len(ids) == len(set(ids))`）。`difficulty_ratings` 若出现，两轴都必须是 1..5 整数（缺一轴或超界直接拒绝）；完全缺省仍合法。旧的无自评记录 JSON 可正常读取，默认 `difficulty_ratings=null`、`learner_profile_updated=false`。完整自评的反馈使 `profile/learner_context.json` 的难度 EWMA 有一次且仅一次增量（重放同 `feedback_id` 幂等），而掌握度更新规则与无自评反馈相同。
5. `TopicCandidate` 在 `exploration_mode == "interdisciplinary"` 时 `len(discipline_ids) >= 2`。
6. `ConceptRegistry` 的 `canonical_name`/`aliases` 全局无冲突，`requires_prerequisite` 图无环；`ArticleIndex` 与磁盘 `Article` 一一对应且字段一致。
7. 所有公开 `data/` 与 `site/` 文件通过隐私泄露扫描：不含 `private_state_dir` 路径、不含 `.private-state`、不含任何环境变量 Token 值；`DomainProfile` 与 `FeedbackRecord` 只出现在私有仓目录树中。
