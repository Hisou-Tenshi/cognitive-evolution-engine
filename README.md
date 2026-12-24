# Cognitive Evolution Engine

一个面向个人长期认知拓展的有限循环 Agent 系统：每天探索一个值得理解的新主题，研究可靠资料，围绕**原理、机制与因果关系**撰写解释型中文科普文章，并根据用户的客观题反馈（带把握度声明）调整后续文章的讲解深度，而不是把学习变成打卡或考试。

> **许可证**：AGPL-3.0（见 [LICENSE](LICENSE)） ｜ **Python**：3.13（`>=3.13,<3.14`）

## 当前开发进度（严格分阶段建设，未实现的功能不会声称已完成）

- [x] **Phase 0 — 环境检查**：已确认 Python 3.13、uv、Git、GitHub CLI 与认证条件。
- [x] **Phase 1 — 架构设计**：已完成并通过审阅（含客观题防蒙反馈与双仓隐私隔离 v1.1 修订）。详见 [`docs/architecture.md`](docs/architecture.md) 与 [`docs/data-schemas-draft.md`](docs/data-schemas-draft.md)。
- [x] **Phase 2 — 项目骨架与基础设施**：项目打包配置、受控学科分类初稿、配置加载与校验、环境变量集中管理、预算守卫、运行状态机与原子 JSON 存储、有限重试、日志隐私脱敏、子进程安全封装、LLM/Embedding Provider 抽象与 OpenAI 兼容薄客户端、Mock LLM/Embedding、pytest/ruff 测试框架。
- [ ] Phase 3 — 知识系统与确定性逻辑（学科分摊统计、选题权重公式、知识 Schema、Embedding 存储与相似度、客观题反馈更新算法）
- [ ] Phase 4 — Agent 工作流与 Prompt（Explorer / Planner / ZPD / Researcher / Writer / Reviewer / Knowledge Updater 与 Context Assembly）
- [ ] Phase 5 — 文章渲染与本地静态网站（Jinja2、本地 vendor KaTeX、5 类页面、本地只读 HTTP 服务器验证）
- [ ] Phase 6 — GitHub Actions 自动化与远端仓库/Secrets 配置（默认手动 Dry Run，不配置 GitHub Pages；需单独授权）
- [ ] Phase 7 — 首次完整试运行与验收（需单独授权，绝不自动发布）

## 核心设计原则

1. **LLM 只做语言智能**：数学统计、权重、判分、Schema、向量检索、预算、状态机、Git 与 HTML 渲染全部用确定性代码。
2. **有限循环**：修订默认最多 2 轮，重规划默认最多 1 次，Researcher 固定 3 步流水线，预算耗尽立即停止。
3. **选题与难度完全分离**：用户反馈只影响教学难度与先修桥接（ZPD），绝不参与选题打分或更换学科。
4. **无角色扮演记忆**：只存结构化客观事实与带置信度的推断画像，按任务动态组装 Context。
5. **防蒙对幻觉的客观题反馈**：单选/多选随机，用户可声明“拿不准（大概推断）”、“完全不会（看不懂题干）”或“完全不会（看懂但不会做）”。判分由代码完成；勾“拿不准”即使蒙对也不会提高能力画像数值。
6. **双仓隐私隔离**：公开仓库只放代码与公开文章/知识数据；个人作答记录、理解画像与运行状态存放在独立**私有仓库**中（通过 `CE_PRIVATE_STATE_DIR` 指向公开仓外部的本地目录），日志经过多层脱敏过滤。

## 本地开发快速开始（当前 Phase 2 可用功能）

环境要求：Python 3.13 与 [`uv`](https://github.com/astral-sh/uv)（或标准 `python3.13 -m venv`）。

```bash
cd /path/to/cognitive-evolution-engine

# 1. 创建隔离虚拟环境并安装开发依赖（也可以用 pip install -e ".[dev]"）
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# 2. 运行全部测试（全程离线 Mock，不调用任何真实付费 API）
.venv/bin/python -m pytest --cov=cognitive_engine --cov-report=term-missing

# 3. 代码风格与静态检查
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .

# 4. 校验配置（不会打印任何密钥）并导出当前已定义的 JSON Schema
.venv/bin/python -m cognitive_engine.cli validate-config
.venv/bin/python -m cognitive_engine.cli export-schemas --output-dir schemas
```

安装后也可直接使用命令行入口 `cognitive-engine`（位于 `.venv/bin/cognitive-engine`）。

## 配置与密钥管理

- 非密结构化配置：`config/settings.yaml`；受控学科分类：`config/disciplines.yaml`（修改需人工审核）。
- **环境变量集中声明**：`config/env.py` 是唯一环境变量注册表，包含非密覆盖映射（如 `LLM_MODEL`、`LLM_BASE_URL`、`CE_TIMEZONE` 等）与密钥变量名清单。业务代码不直接调用 `os.getenv`。
- 本地开发：复制 `.env.example` 为 `.env`（`.env` 已被 `.gitignore` 忽略），使用 `uv run --env-file .env ...` 加载环境变量。
- 密钥一律使用 Pydantic `SecretStr` 封装，序列化/日志/repr 均不输出明文，同时自动注册进日志脱敏过滤器。

## 私有状态目录约束

个人反馈与运行状态存放于私有仓库。配置 `CE_PRIVATE_STATE_DIR` 时，路径解析后**必须位于公开仓库工作区之外**（否则加载配置时拒绝启动，防止隐私数据混入公开仓库）。Phase 2 已提供私有状态目录与运行状态的基础设施（`RunStore`、原子 JSON 写入、文件锁）；私有 Git 远端仓库将在 Phase 6 经确认后创建。

## 许可证

本项目以 **GNU Affero General Public License v3.0（AGPL-3.0）** 授权开源（见 `LICENSE`）。
后续前端将本地 vendor 的 KaTeX 遵循其自身 MIT 许可证并附带许可证文本。
