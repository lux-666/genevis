<a id="deployment-entry-points"></a>

# 部署入口

本页是部署边界图，区分主机准备与运行证据验收。运行、冻结、评审和恢复契约由[运行与恢复](../user_guide/run-and-recovery.md)拥有，本页不重复定义。

## 独立分发与验收

0.1.0a6 已通过测试机独立小样本验收。Skill ZIP 包含一份环境映射示例和两对输入与运行模板，分别用于从原始材料开始和从已有组装进入 Dedup。Review、Hi-C、精修和 TUI 保有各自的验收，不能据此推断 Skill 已能独立引导所有这些任务。

| 内容 | 分发位置 |
|---|---|
| 运行知识 | wheel 内的描述符、方法目录、Assembly 路线和方法指导 |
| 操作知识 | 同版本 Skill ZIP，含 `skills/gene-agent/` 的速查与草稿模板、`docs/examples/` 的环境配置示例 |
| 论文案例 | 主机外置目录，通过 `assembly.case_source` 按运行选用 |
| NCBI 快照、BUSCO lineage 和参考 FASTA | 主机或输入数据，按工作流安装和声明 |

在开发检出的构建环境中安装 Hatchling，运行 [分发构建命令](../../scripts/build_distribution.py)。产出 wheel 和 Skill ZIP。wheel 文件清单会核对 Git 跟踪的来源。由 `app/version.py` 导出 wheel、CLI 和 Skill 的版本。正式打 tag 时使用 CLI 报告的版本，例如 `v0.1.0a6`。历史 `v0.1.0-alpha.5` 继续作为实验基线。

```bash
python scripts/build_distribution.py /path/to/dist
```

目标主机用 `python -m pip install /path/to/gene_agent-0.1.0a6-py3-none-any.whl` 安装本批 wheel。将 Skill ZIP 解压到目标项目的 `.agents/skills/`，或解压到当前用户的 `~/.agents/skills/` 跨项目使用。确认 `gene-agent/SKILL.md`、`references/` 和 `templates/` 随目录一起保留。用 `gene-agent --version` 对照 Skill 的 `VERSION`。配置外部工具后将 `GENE_AGENT_ENVS_CONFIG` 设为活动映射的绝对路径，可用 `gene-agent bootstrap --config PATH` 初始化。

CI 在检出目录之外验证安装后的知识加载、配置校验、预检错误、最小启动及状态查询。下一版发布还应从解压后的 Skill 检查以下内容，再执行[不同模型的独立黑盒验收](../architecture/reference/conformance.md#agent-black-box)。

- 每条声明支持的常规任务都有可用的随包模板和操作说明。逐一检查引用文件存在、命令与所装版本一致。未覆盖的任务写明限制，操作步骤不依赖仓库路径或内部 Python 接口。
- 按任务列出用户需提供的事实、可从输入读取的事实和必须确认的选择。字段说明给出所在文件、类型、可选值、必填条件、省略行为、路径基准及常见错误。说明如何配置模型、接入案例库、核对启动摘要和查询运行证据。
- 填写用的模板不预授执行或审批权限，不预选样本先验、对照策略或等待方式。完整示例与待填模板明确分开。用已知用户答复补全草稿后校验，另测缺项时能否停下来。

<a id="one-authority-per-operation"></a>

## 每项操作一个权威入口

| 操作 | 权威入口 | 职责 | 不负责 |
|---|---|---|---|
| Bootstrap | 可选 `gene-agent bootstrap` / `bootstrap --update` 助手 | 生成、扩展、验证活动环境映射、声明的包探针及映射内每个方法项 | 映射独占写入、包安装、生物学输入或运行会话 |
| 主机就绪 | [`scripts/server_check.sh`](../../scripts/server_check.sh) | 只读检查编排器前置条件、显式 RunConfig 的固定阶段方法/包闭包和主机数据库；默认五阶段 contig 模板 | 延迟 Assembly 候选就绪、LLM 可达性、私有输入或生物学执行 |
| 代码验证 | [`scripts/server_test.sh`](../../scripts/server_test.sh) | 格式、lint、类型检查、普通 pytest、compileall、diff 检查 | 主机就绪或真实数据端到端验收证明 |
| 冻结计划验收 | `python -m app.diagnostics.route_acceptance --run-dir PATH` | 只读审计冻结 RunConfig 投影的全部 occurrence、进程/收集、交接和适用的最终 Review；`--compare-hic-execution-from PATH` 仅用于独立 Hi-C 切片的恢复前后比较 | 运行工具或改变决策；退出 0 仅证明执行证据完整，生物学质量另行比较 |

<a id="host-configuration-lifecycle"></a>

## 主机配置生命周期

`docs/examples/envs.yaml.example` 是通用种子，只在活动主机映射缺失时供初始化。默认活动映射 `config/envs.yaml` 是机器本地部署状态，必须保持忽略/未跟踪。所有公共就绪路径选择同一映射：显式 `bootstrap --config PATH` 对该次 bootstrap 优先，其次 `GENE_AGENT_ENVS_CONFIG`，最后仓库默认。命令可能从检出目录外启动时，应使用绝对覆盖路径；相对覆盖按调用者当前目录解析，默认路径锚定检出目录。

操作者可直接创建和编辑活动映射及项目 `.env`，bootstrap 可选。人工和辅助编辑使用同一运行格式，之后均可运行 bootstrap 校验。

默认 bootstrap 采集核心 Conda 目标，并询问是否配置可选 Assembly Review 数据库和 AutoHiC 组。资源尚未安装时可以跳过，bootstrap 仍预览并发布其余有效计划。以后重跑普通命令或手改 YAML 添加缺失组。`--update` 通过同一预览/确认流程替换已管理的选定字段。

Bootstrap 检查活动映射中每个声明的包、方法、数据库，包括主机暴露的 Assembly 候选。省略可选组不是 bootstrap 错误；但 `server_check.sh` 或确认运行的就绪检查在工作流需要该组时仍会拒绝。

Bootstrap 不安装 Conda 环境、工具、数据库、BUSCO lineage、模型或 LLM 服务。它们由操作者配置，通过活动映射或私有环境配置引用。

命令假定当前 shell 已激活文档约定的 `gene_agent` 编排器环境。该名称是安装惯例，不从主机映射解析；工具环境才从映射解析。

```bash
gene-agent bootstrap
```

该命令是辅助配置入口，不是执行的强制前置步骤。人工准备的活动映射可直接进入相应就绪检查。

<a id="verification-sequence"></a>

## 验证顺序

Python 运行版本由 [`app/version.py`](../../app/version.py) 单一拥有，
`pyproject.toml` 的 Hatch 元数据从该文件读取；不要在 `app/__init__.py` 或
部署脚本另写版本号。应用要求 Python 3.11+，CI 固定 Python 3.12。运行时和开发
依赖的可复现解析边界是 [`constraints/ci.txt`](../../constraints/ci.txt)，它锁定
CI/部署回归所验证的直接闭包版本；`pyproject.toml` 仍是依赖声明的权威来源。

安装并激活编排器环境后立即运行代码验证。CI 使用同一约束文件安装 editable
wheel 并调用现有 `scripts/server_test.sh`，不维护第二套测试或 scanner。主机配置完成后检查 contig 就绪：

```bash
bash /path/to/gene_agent/scripts/server_test.sh
bash /path/to/gene_agent/scripts/server_check.sh
```

`server_check.sh` 使用 `gene-agent run` 共用 Python 就绪代码导出固定阶段方法闭包，刻意不维护 shell 工具列表。Assembly 方法选择延迟到上游证据具备后，候选在 Assembly 入口从冻结依赖快照解析并检查。规范 contig 模板含 Assembly Review，因此也校验活动映射中 BUSCO lineage 与 NCBI 根下快照。真实运行还校验 manifest 和所选 LLM 端点。独立切片或完整 HiFi 工作流应将编辑后的 RunConfig 作为脚本首参；RunConfig 的阶段配置和授权也是验收唯一来源，Inventory 由冻结计划隐式加入。模板、执行、分离 Hi-C 恢复及运行后检查由[运行与恢复](../user_guide/run-and-recovery.md#independent-slice-server-runbook)拥有。

当前冻结计划是 RunConfig 投影出的线性 occurrence 序列，不是通用并行 DAG；重复 stage 不去重。LangGraph 负责 occurrence 内的审批、恢复和参数重试回环，不能改变已冻结的顺序。论文公开数据评估流程见[运行与恢复](../user_guide/run-and-recovery.md#public-data-comparison)。

Bootstrap 成功不证明 `server_check.sh` 一定成功；`server_check.sh` 成功也不证明活动映射的全部声明健康。两者范围不同，应在实际执行的检出目录检查。若 bootstrap 使用 `--config PATH`，则为 `server_check.sh` 和真实运行导出同一绝对 `GENE_AGENT_ENVS_CONFIG`。

`server_test.sh` 是代码级回归门禁，运行格式、lint、mypy、普通 pytest、compileall 和 `git diff --check`，明确排除 `real_tool`。它不是实际数据或生物工具冒烟框架。完整工作流前按[分层验收顺序](../user_guide/run-and-recovery.md#acceptance-order-code-tests-before-real-end-to-end-runs)执行：代码测试、小工具冒烟、contig 端到端、独立 Hi-C/finishing 切片、完整真实端到端。复用操作者已有五阶段运行证据，不强迫重跑已覆盖方法。未关闭的全路径验收边界只在[架构一致性](../architecture/reference/conformance.md#five-stage-real-tool-contig-acceptance-is-not-automated)记录。

新主机安装见[新主机配置](migration.md)；Mac/Git 交接见[Mac 开发与服务器执行](mac_dev_server_pull.md)；启动和恢复会话见[运行与恢复](../user_guide/run-and-recovery.md)。
