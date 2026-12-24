# Phase 6 移交说明与跨仓库 GitHub Pages 发布方案

> 状态：Phase 0–5 已完成并仅在本地提交；Phase 6 尚未开始，**未创建任何远端仓库、未添加 git remote、未 push、未创建/启用 GitHub Actions workflow**。本文档面向接手的 Agent 与用户确认，所有需要授权或决策的事项集中列在第 7 节。

## 1. 当前状态总览（截至 2026-12-24）

- 代码仓库（本地，无 remote）：`~/Documents/GitHub/cognitive-evolution-engine`，分支 `main`，HEAD `2b2e3f6`（Phase 5 提交，工作区干净）。
- 私有状态目录（本地 git 仓，无 remote）：`~/Documents/GitHub/cognitive-evolution-engine-state`，初始 commit `e898e30`；真实运行与预览都在这里，**任何私有画像/运行产物都不得进入代码仓或 Pages 仓**。
- 已完成阶段与本地提交：
  - Phase 2 `c077062`、Phase 3 `3cd9193`、Phase 4 `2f013d7`、Phase 5 `2b2e3f6`。
- 质量现状：全量离线测试 **124 passed**、总覆盖率 **90%**、`ruff check` 全绿、`-W error::ResourceWarning` 零告警；JSON Schema **31 个**（`schemas/settings.schema.json` 已同步）。
- 真实接口 Dry Run 预实测成功：run_id `20261224T085311Z-9fcc1c`，`status=completed`、`dry_run=true`、`published=false`、18 次 LLM 调用、242,209 Token、8 查询、15 抓页、1 轮修订；文章 5,169 字、6 题、12 来源；预览在私有 `runtime/runs/20261224T085311Z-9fcc1c/dry_run_preview/`（`site/` 109 文件 19 页 + `data/`）。
- 当前本地预览：`cognitive-engine serve --site-dir <私有>/runtime/runs/20261224T085311Z-9fcc1c/dry_run_preview/site --port 8000`，访问 `http://127.0.0.1:8000/`。

## 2. 关键原则与硬约束（接手必读）

1. **LLM 只做语言智能**，其余全部确定性代码；有限循环：修订 ≤2 轮、重规划 ≤1 次、Researcher 固定 3 步、预算硬顶（30 次 LLM 调用 / 400,000 Token / $2.0）。
2. **选题与难度严格物理隔离**：`selection/` 与 Explorer/价值评估/判重/研究 Context 禁止读取画像与反馈（有 AST 测试与运行时硬断言）。
3. **双仓隐私隔离**：私有状态目录必须在公开仓工作区之外；反馈与画像权限 `0o600`；公开树发布前经过隐私扫描（密钥、私有路径、token 形态）。
4. **本地构建产物不上传代码仓**：真实发布时，公开数据（`data/`）与渲染站点（`site/`）写入 **GitHub Pages 仓库**，而不是提交到 `cognitive-evolution-engine` 代码仓。代码仓只保留源码、配置、模板、静态资源与初始空 `data/` 占位（供离线开发/测试）。
5. **git 仅本地**：未经用户明确确认，不添加 remote、不 push、不创建远端仓库、不启用定时 workflow、不创建或启用付费外部 API。
6. 所有密钥只从环境变量读取，不在 YAML/文档/日志中输出明文；`.env` 权限 `0o600` 且被 `.gitignore` 忽略。

## 3. 远端仓库现状探测结果（2026-12-24，只读）

| 仓库 | 是否存在 | 可见性 | 说明 |
|---|---|---|---|
| `Hisou-Tenshi/cognitive-evolution-engine` | 不存在 | — | 待 Phase 6 经用户确认后创建（公开，AGPL-3.0） |
| `Hisou-Tenshi/cognitive-evolution-engine-state` | 不存在 | — | 待 Phase 6 经用户确认后创建（私有） |
| `Hisou-Tenshi/Hisou-Tenshi.github.io` | 已存在 | PUBLIC | 现有个人主页站点，**非空**，不可覆盖根目录 |

### 3.1 `Hisou-Tenshi.github.io` 详细探测

- 默认分支 `main`（唯一分支，**无分支保护**）；描述 `rebuild target (temporary name)`；主页 `https://hisoutenshi.uk/`。
- GitHub Pages：`build_type=legacy`、`source={branch: main, path: /}`、`cname=hisoutenshi.uk`、`https_enforced=true`、`status=built`。即 `main` 分支根目录直接部署，根 `CNAME` 指向自定义域名 `hisoutenshi.uk`。
- 根目录已有内容：`index.html`、`404.html`、`CNAME`、`.nojekyll`、`_config.yml`、`README.md`、`LICENSE`、`CONTENT-LICENSE.md`、`THIRD_PARTY_NOTICES.md`、`DESIGN-SOURCES.md`、`.staticrypt.json`、`vault_build.mjs`、`generate_playlist.py`、`about-us/`、`blogs/`、`changelog/`、`contact-us/`、`download/`、`privacy-policy/`、`terms-and-conditions/`、`sites/`、`static/`、`tools/`、`template/`、`scripts/`、`__pycache__/`、`.vscode/`、`.github/workflows/`。
- 现有 Actions：
  - `data.yml`（`refresh site data`）：`schedule` 每小时 :17 + `workflow_dispatch` + `push`（仅 `scripts/**`、该 workflow 文件路径）。刷新 `static/data/{bangumi,repos}.json` 并提交；push 被拒时 `git reset --hard origin/main` 后重新生成再 push（不会丢弃我们已推送的提交）。
  - `purge-cache.yml`（`purge-cloudflare-cache`）：**任意 push 到 `main`** 都会触发，先跑 `node scripts/stamp-assets.mjs --check` 再等待 Pages 构建并清理 Cloudflare 缓存。
- 资源戳记脚本 `scripts/stamp-assets.mjs` 的匹配规则（已核对源码）：
  - HTML 只处理根路径 `/static/...` 的 `src|href|content|data-src|data-full|poster|srcset|imagesrcset`，并校验 `/static/...` 引用存在；
  - CSS 只处理 `url(...)` 相对/绝对引用；
  - 本项目的 `static/css/style.css` **不含任何 `url(`**，且子路径部署后 HTML 引用为 `/cee/static/...`（不以 `/static/` 开头），因此不会触发该脚本的改写或 `--check` 失败。
- 结论：**根目录部署会覆盖现有个人主页，不可行**；只能在子目录发布，或另建独立 Pages 仓库。

## 4. 跨仓库发布方案

### 4.1 方案 A（推荐）：在 `Hisou-Tenshi.github.io` 的子路径 `/cee/` 发布

- 公开访问地址：`https://hisoutenshi.uk/cee/`（GitHub 原地址 `https://hisou-tenshi.github.io/cee/` 重定向到自定义域名）。
- 配置变更（`config/settings.yaml`）：
  ```yaml
  site:
    title: "Cognitive Evolution Engine"
    domain: "hisoutenshi.uk"
    base_url: "https://hisoutenshi.uk/cee/"
    base_path: "/cee"
  ```
  模板通过 `{{ site.root }}` 生成链接，渲染器与 `linkcheck.py` 已支持 `site.base_path`，`/cee/` 子路径可正常校验；本地预览仍可直接用 `serve --site-dir <staging>/site` 从根路径访问（不影响相对资源）。
- 写入 Pages 仓的目录结构（只触碰 `cee/`，根目录文件与 `CNAME` 一律不动）：
  ```text
  Hisou-Tenshi.github.io/
  └── cee/
      ├── index.html, 404.html, about/, articles/, disciplines/, knowledge/, static/ ...
      └── data/            # 可选：公开 JSON 数据集（过滤 .lock/.gitkeep/embeddings）
  ```
  说明：staging 的 `site/` 内容直接铺在 `cee/` 下（不是 `cee/site/`），这样 `/cee/` 才能命中 `cee/index.html`；`data/` 是公开机器可读数据集，页面本身不依赖它，可按需同步到 `cee/data/`（建议过滤掉 `.articles.lock`、`.knowledge.lock`、`.gitkeep` 与 `embeddings/`）。
- 推送方式：由代码仓的 Actions 在运行成功后，用具备 `Hisou-Tenshi/Hisou-Tenshi.github.io` `contents:write` 权限的 Token 检出 Pages 仓，仅将 staging 的 `site/`（及可选 `data/`）同步到 `cee/`，仅 `git add cee`，无差异则不提交；提交后 `git push origin main`（必要时 `git pull --rebase` 重试以避让每小时的数据提交）。
- 与现有工作流的兼容性评估：
  - `stamp-assets.mjs --check`：不会命中 `/cee/...` 与无 `url()` 的 CSS，可通过；
  - `purge-cache.yml`：每次 CEE 发布都会额外触发一次 Cloudflare 缓存清理与 Pages 构建等待（可接受，但需观察其 Cloudflare secrets 是否始终有效）；
  - `data.yml`：每小时提交 `static/data`，冲突时硬重置到 `origin/main` 后重生成再推，不会回退 `cee/`；并发推送时我们的同步脚本应做 `pull --rebase` 重试；
  - Pages 为 legacy 构建且根目录有 `.nojekyll`，子目录静态文件会原样发布。
- 优点：不新建仓库、沿用现有自定义域名与 HTTPS、不影响现有个人主页 URL。
- 风险：每次发布触发现有站点的 purge/Pages 重建；与现有工作流共享 `main` 分支（需做好仅写 `cee/` 的约束与重试）。

### 4.2 方案 B（备选）：新建独立项目 Pages 仓库

- 新建公开仓库（例如 `Hisou-Tenshi/cognitive-evolution-engine-site`），`main` 分支根目录直接放渲染站点（可加 `site.base_path: ""` 或 `"/cognitive-evolution-engine"` 视仓库名而定），在仓库 Settings → Pages 启用 `main:/`。
- 优点：与现有个人主页及其工作流完全隔离，发布冲突最少；可直接用 `publish_run` 的现有根目录语义。
- 代价：需要用户确认新建公开仓库并开启 Pages；访问地址为 `https://hisou-tenshi.github.io/<repo>/`（在用户站已绑定 `hisoutenshi.uk` 时通常也会以 `https://hisoutenshi.uk/<repo>/` 提供，需实际验证）；若要挂到自定义域名子路径仍需 `base_path` 配合。

### 4.3 方案对比

| 维度 | 方案 A：`Hisou-Tenshi.github.io/cee/` | 方案 B：独立 Pages 仓 |
|---|---|---|
| 新建仓库 | 否 | 是（需用户确认） |
| 访问地址 | `https://hisoutenshi.uk/cee/` | `https://hisou-tenshi.github.io/<repo>/`（或自定义域子路径） |
| 对现有主页影响 | 仅新增 `cee/` 目录；触发其 purge 工作流 | 无 |
| 需要改代码 | 发布目标子路径映射 + `site.base_path` | 基本沿用现有 `publish_run`（确认根目录布局） |
| 冲突风险 | 低（仅写 `cee/`，需 rebase 重试） | 无 |
| 推荐度 | **推荐**（不新增仓库，符合“存到真正的 GitHub Pages 里”） | 备选 |

### 4.4 发布链路与 Phase 6 需要补的代码点（尚未实现）

现状（Phase 5）：`cognitive-engine run --no-dry-run --public-repo-root <dir>` 会在 `<dir>` 根目录对 `data/{articles,knowledge,exploration,embeddings}` 与 `site` 做两步 rename 原子发布；Dry Run 只在私有 `runtime/runs/<run_id>/dry_run_preview/` 生成预览，公开零写入。

真实跨仓发布时建议的流水线（Actions 内）：

1. 检出代码仓（只读）。
2. 检出私有状态仓到 `CE_PRIVATE_STATE_DIR`（Token：`PRIVATE_STATE_REPO_TOKEN`，只对该私有仓有 `contents:write`；运行产物、画像、账本都在这里）。
3. 检出 Pages 仓到临时目录（Token：`PAGES_REPO_TOKEN`，只对 Pages 仓有 `contents:write`）。
4. 准备临时 public root：把 Pages 仓 `cee/data/` 中已有的公开 `data/` 复制到临时 public root 的 `data/`（首次为空时用代码仓初始空 JSON 初始化）。
5. 执行 `cognitive-engine run --no-dry-run --live-llm --public-repo-root <temp_public_root>`（配置 `site.base_path: "/cee"`；或先 `--dry-run --live-llm` 仅产出预览，由人工触发发布）。
6. 门禁（Schema/学科/长度/引用/来源/客观题/隐私扫描/链接检查）全部在 `publish_run` 内执行，失败即不进入步骤 7。
7. 同步脚本（Phase 6 新增，建议 `scripts/sync_pages_repo.py` 并配单测）：将 `<temp_public_root>/site/*` 复制到 `<pages>/cee/*`，可选将 `<temp_public_root>/data/`（过滤锁文件/`.gitkeep`/`embeddings`）复制到 `<pages>/cee/data/`；仅 `git add cee`；无差异跳过；提交信息如 `chore(site): publish <run_id>`；push 失败时 `git pull --rebase origin main` 后重试（≤3 次）。
8. 可选校验：请求 `https://hisoutenshi.uk/cee/` 与文章页返回 200。

> 代码改造提示：如果希望保持 `publish_run` 的原子语义在 Pages 仓生效，可给 `AtomicPublisher` / `publication.py` / `cli.py` 增加“站点子路径 / 数据子路径”映射参数（例如 `site_subdir="cee"`、`data_subdir="cee/data"`），让两步 rename 在 `<pages>/cee` 内完成；或者在临时 public root 完成原子发布后由同步脚本做原子目录替换（`cee` 目录整体 rename）。无论哪种方式，**都不能**把 `site/` 或真实 `data/` 写回代码仓。

### 4.5 Actions workflow 草案（仅方案，不创建、不启用）

- 建议文件：代码仓 `.github/workflows/daily.yml`（`docs/architecture.md` §262 已有规划）。
- 触发：默认仅 `workflow_dispatch`（输入：`dry_run` 默认 `true`、`target_date` 可选、`live_llm` 默认 `false`）；`schedule`（每日定时）以注释形式保留，待用户明确授权后再启用。
- 权限：`permissions: contents: read`（代码仓只读）；对私有仓与 Pages 仓的写权限通过 secrets 中的 Token 完成。
- 步骤骨架：
  1. `actions/checkout` 代码仓；
  2. `actions/setup-python` 3.13 + 安装依赖（`pip install -e .` 或 `uv sync`）；
  3. `actions/checkout` 私有状态仓到 `${{ runner.temp }}/state`（`token: ${{ secrets.PRIVATE_STATE_REPO_TOKEN }}`），设 `CE_PRIVATE_STATE_DIR`；
  4. `actions/checkout` Pages 仓到 `${{ runner.temp }}/pages`（`token: ${{ secrets.PAGES_REPO_TOKEN }}`）；
  5. 准备临时 public root（复制 `pages/cee/data`，首次为空则用代码仓初始空 JSON）；
  6. 运行测试（可选）与 `cognitive-engine run`（按输入决定 `--dry-run`/`--live-llm`/`--no-dry-run`）；
  7. 仅当 `dry_run=false` 且 `run` 成功时执行同步脚本并 push Pages 仓；
  8. 上传运行摘要（脱敏后的 JSON 输出）为 artifact（不包含密钥与私有路径）。
- 所需 Secrets（只列名称与用途，绝不写值）：
  - 代码仓 Secrets：`LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`、`LLM_PROVIDER`（如需要）、`EMBEDDING_API_KEY`、`EMBEDDING_BASE_URL`、`EMBEDDING_MODEL`、`TAVILY_API_KEY`、`PRIVATE_STATE_REPO_TOKEN`、`PAGES_REPO_TOKEN`；可选 `CE_TIMEZONE`、`CE_MAX_COST_USD`、`CE_MAX_TOTAL_TOKENS`、`CE_CROSSREF_MAILTO`、`EMBEDDING_DIM`（默认 2560）、`EMBEDDING_SEND_DIMENSIONS`（默认 true）。
  - `PRIVATE_STATE_REPO_TOKEN`：对 `Hisou-Tenshi/cognitive-evolution-engine-state` 有 `contents: write` 的 fine-grained PAT（或 classic PAT `repo`）。
  - `PAGES_REPO_TOKEN`：仅对 `Hisou-Tenshi/Hisou-Tenshi.github.io` 有 `contents: write` 的 fine-grained PAT；若方案 B 则改为新 Pages 仓。
  - 建议两个 Token 分开存放、最小权限；`.env` 本地文件权限保持 `0o600`，不进仓库。
- 远端创建（待用户确认后执行）：创建公开代码仓并推送本地 `main`（AGPL-3.0）；创建私有状态仓并推送本地初始 commit；在代码仓配置上述 Secrets；如需定时任务，再启用 `schedule`。

## 5. 当前配置与已完成的真实验证（2026-12-24）

- **LLM**：DeepSeek 中转 `deepseek-v4.1-flash`（`LLM_BASE_URL` 为 OpenAI 兼容中转），`llm.fallback_to_default=true`（全阶段最终兜底）；`llm.max_output_tokens=32768`。
- **Embedding**：Qwen `qwen3.7-text-embedding`，已切换为 **2560 维**：
  - `config/settings.yaml`：`embedding.dim: 2560`、`embedding.send_dimensions: true`；`.env` 同步 `EMBEDDING_DIM=2560`、`EMBEDDING_SEND_DIMENSIONS=true`；`.env.example` 已同步。
  - 真实验证 1 次：返回维度 2560、L2 范数 1.0。切换维度会使旧向量索引 manifest 指纹不匹配，需要重建（当前公开 `data/embeddings/` 为空，无历史数据受影响）。
- **通用搜索**：`research.web_search_provider: "tavily"`、`tavily_search_depth: "basic"`（`basic` 更省额度）；检索链为 OpenAlex → Crossref → Tavily（有 `TAVILY_API_KEY` 时）→ DeepSeek 搜索（默认关闭）。Tavily 免费额度 **rpm 100 / 月 1000**，请省着用：真实测试只做了 1 次 `basic` 搜索（`max_results=3`），返回 3 条且解析为 `search_provider="tavily"`；**尚未**用 Tavily 跑完整 Dry Run。
- **DeepSeek 自带付费搜索可行性探测**（极少量请求，仅探测）：
  - `GET /v1/models` → 200，仅 `deepseek-v4.1-flash`、`deepseek-v4-pro`；
  - `POST /v1/search` → 404 `Invalid URL`（无独立搜索端点）；
  - `POST /v1/responses` 带 `tools:[{"type":"web_search"}]` → 200，但输出仅 `reasoning` + `message`，无 `web_search_call`、`annotations=[]`，URL 来自模型记忆（未真实执行搜索）。
  - 结论：当前中转不提供可用的内置/付费搜索端点，`research.deepseek_search_enabled` 保持 `false`，保留 `DeepSeekSearchProvider` 与配置占位，待有可用端点时按类 docstring 的 HTTP 契约接入。
- **本地预览**：`http://127.0.0.1:8000/`（run `20261224T085311Z-9fcc1c` 的 `dry_run_preview/site`）。

## 6. 常用命令与验收清单

```bash
# 离线全量测试（沙箱内需指定可写 TMPDIR）
mkdir -p .test-tmp
TMPDIR="$PWD/.test-tmp" .venv/bin/python -m pytest \
  --basetemp="$PWD/.test-tmp/run-$(date +%s)" \
  -q -W error::ResourceWarning --cov=cognitive_engine --cov-report=term-missing

# 静态检查
.venv/bin/python -m ruff check src tests scripts
.venv/bin/python -m ruff format --check src tests scripts

# 导出 Schema（应为 31 个）
.venv/bin/cognitive-engine export-schemas --output-dir schemas

# 离线 Mock Dry Run（零外部调用）
.venv/bin/cognitive-engine run --dry-run --target-date 2026-12-24

# 真实接口 Dry Run（隔离输出，公开零写入；会消耗 LLM/Embedding 与搜索额度）
.venv/bin/cognitive-engine run --dry-run --live-llm --target-date 2026-12-24

# 本地预览已有 Dry Run 站点
.venv/bin/cognitive-engine serve \
  --site-dir <私有状态目录>/runtime/runs/<run_id>/dry_run_preview/site --port 8000

# 本地验证脚本（临时端口只读服务器）
.venv/bin/python scripts/verify_local_site.py \
  --site-dir <私有状态目录>/runtime/runs/<run_id>/dry_run_preview/site
```

交接验收应满足：测试全绿、ruff 全绿、`export-schemas` 无差异、`data/` 初始空 JSON 未被真实运行改写、代码仓无真实构建产物（无 `site/`、无 `.staging/`、无真实文章数据）。

## 7. 待用户确认/决策事项（Phase 6 开始前）

1. **Pages 发布位置**：选方案 A（`Hisou-Tenshi.github.io` 子路径 `/cee/`）还是方案 B（新建独立 Pages 仓，名称待定）？
2. **远端仓库创建**：是否授权创建 `Hisou-Tenshi/cognitive-evolution-engine`（公开，AGPL-3.0）与 `Hisou-Tenshi/cognitive-evolution-engine-state`（私有），并推送本地历史？
3. **Token 与 Secrets**：是否由用户创建 `PRIVATE_STATE_REPO_TOKEN`、`PAGES_REPO_TOKEN`（最小权限）并在代码仓配置其余 Secrets？本地是否也要把 Pages 仓路径/Token 写入 `.env`（不提交）？
4. **Workflow 启用范围**：Phase 6 是否仅创建 `workflow_dispatch` 手动 workflow（默认 `dry_run=true`），`schedule` 保持注释/停用，待 Phase 7 验收后再启用？
5. **是否允许在 Phase 6 跑一次真实 Tavily 全链路 Dry Run**（约消耗 8 次 Tavily 搜索额度，月度免费 1000；也可继续省额度只做离线/单点验证）。
6. **反馈收集后端**：当前静态站只支持本地导出/复制反馈 JSON，无任何网络请求；是否保持现状（后续可选 GitHub Issues/表单等），还是 Phase 6/7 另设计收集方式？

## 8. 已知未完成/风险清单

- 未用 2560 维 Embedding 重新跑完整 Dry Run（切换后尚未有真实运行；索引为空，无旧数据冲突）。
- 未用 Tavily 跑完整 Researcher 流程（仅 1 次真实 `search` 验证；节省免费额度）。
- DeepSeek 付费搜索仅有配置占位与探测结论，未接入真实端点。
- `publish_run` 目前按“公开仓根目录 + `site/`”语义发布，尚未实现子路径（`/cee/`）目标映射与 Pages 仓同步脚本；这是 Phase 6 的主要代码增量。
- 远端公开/私有仓库、Secrets、Actions workflow 均未创建/配置。
- 现有 `Hisou-Tenshi.github.io` 每次 push 会触发 `purge-cache.yml`（Cloudflare 缓存清理）；如方案 A 上线后出现频繁构建/清理，可评估改由独立仓库（方案 B）或调整触发策略（需用户授权改动现有站点仓库）。
- 本地预览服务器仅监听 `127.0.0.1`，不是部署方案。
