<a id="gene-agent-architecture-map"></a>

# Gene Agent 架构地图

本目录是当前设计的关系图，不是线性手册。从要回答的问题出发，选择一个专题，只沿任务所需的契约关系继续阅读。

架构入口首先提供两个互补索引：

- [`topics/system-map.md`](topics/system-map.md)：系统职责和最短完整运行流程。
- [`langgraph-implementation-map.md`](langgraph-implementation-map.md)：当前图节点、方法、参数流程、验证与欠账状态。

详细文档分为两层：

- [`topics/`](topics/system-map.md)：解释系统行为与子系统连接。
- [`reference/`](reference/data-contract.md)：维护精确契约、schema、不变量与一致性边界。

目录位置决定阅读深度，不决定依赖方向。每个专题声明输入来源、输出对象以及精确规则的权威参考契约。实现地图是本导航旁的跨领域状态投影，既不是专题，也不是契约权威。

<a id="system-graph"></a>

## 系统关系图

```mermaid
flowchart LR
    operator["操作者"] --> run["结构化 gene-agent run"]
    operator --> tui["可选 TUI 与规划"]
    skill["本机 CLI 操作 Skill"] -.-> agent["同机 Coding Agent"]
    operator --> agent
    agent --> run
    operator --> rerun["rerun-assembly 复用已有结果"]
    run -->|读取文件| inputs["manifest + RunConfig"]
    tui -->|确认草稿后生成| inputs
    rerun -->|准备新会话配置| inputs
    inputs --> prepare["统一校验与规范化"]
    prepare --> start["共享启动与预检"]
    start --> freeze["整次运行输入冻结"]
    freeze --> orchestration["运行时编排"]
    orchestration --> stage["编译后的阶段子图"]
    stage --> execution["方法执行"]
    execution --> data["数据与存储"]
    data --> evidence["执行证据"]
    data --> resources["资源交接"]
    stage --> review["按需进入评审门禁"]
    review --> decision["人工或已授权的自动决定"]
    decision --> resume["持久决策事务"]
    resume --> orchestration
```

操作者或同机 Coding Agent 通过 `run` 提交配置文件。TUI 确认草稿后在内存中生成 manifest 和 RunConfig，`rerun-assembly` 则为新会话准备这两份输入。三个入口都调用 `prepare_session_inputs` 校验和规范化输入，再交给 `start_prepared_run` 启动。评审和恢复沿用原会话。[入口职责](topics/system-map.md#local-cli-agents) · [共享启动](topics/runtime-orchestration.md#unified-interactive-execution)

整次运行冻结 manifest、运行配置和依赖快照。进入具体方法后，系统在 `Runner` 启动前另行冻结这一次尝试。

<a id="topic-router"></a>

## 专题导航

| 问题 | 入口 | 按需继续 |
|---|---|---|
| 整个系统是什么？ | [`topics/system-map.md`](topics/system-map.md) | 该页链接的运行时、数据与阶段契约 |
| 从目录和目标到执行，哪些决定需要用户确认？ | [同机 Coding Agent 与 Skill](topics/system-map.md#local-cli-agents) | [只读规划与授权](topics/tui-and-planning.md#readonly-plan)、[机器响应契约](reference/data-contract.md#cli-plan-response)、[独立黑盒验收](reference/conformance.md#agent-black-box) |
| Coding Agent 如何在没有源码的情况下按用户给的参考图作图？ | [结果定位与自定义绘图](topics/system-map.md#custom-figures) | [产物索引](reference/data-contract.md#8-artifact-index)、[独立黑盒验收](reference/conformance.md#agent-black-box) |
| 结构化文件或 TUI 请求如何成为一次运行？ | [`topics/tui-and-planning.md`](topics/tui-and-planning.md) | [`topics/runtime-orchestration.md`](topics/runtime-orchestration.md)、冻结数据契约 |
| 父图如何路由？ | [`topics/runtime-orchestration.md`](topics/runtime-orchestration.md) | 阶段契约与评审/恢复 |
| 命令如何冻结、执行和收集？ | [`topics/execution.md`](topics/execution.md) | 执行生命周期与执行证据 |
| 每种事实存放在哪里？ | [`topics/data-and-storage.md`](topics/data-and-storage.md) | 数据、资源与证据契约 |
| 评审如何采纳候选、恢复或提出重试？ | [评审与恢复](topics/review-and-resume.md) | [Assembly 内部质量迭代（暂缓）](topics/review-and-resume.md#assembly-quality-retry) |
| 方法参数如何提出并获批？ | [`topics/parameter-recommendation.md`](topics/parameter-recommendation.md) | 参数与执行契约 |
| bootstrap 负责什么？ | [`topics/bootstrap.md`](topics/bootstrap.md) | 描述符与治理契约 |
| AutoHiC 路径有什么不同？ | [`topics/autohic.md`](topics/autohic.md) | 参数、执行与资源契约 |
| TUI 能从 clean reads 或组装开始吗？ | [`topics/tui-midstage-entry.md`](topics/tui-midstage-entry.md) | 显式入口模式、材料验证及统一冻结 |

<a id="reference-registry"></a>

## 参考契约注册表

仅在需要精确契约时阅读这些文档。

| 权威契约 | 职责 |
|---|---|
| [`reference/data-contract.md`](reference/data-contract.md) | [CLI 规划响应](reference/data-contract.md#cli-plan-response)、冻结步骤、[评审等待与门禁动作](reference/data-contract.md#review-wait-policy)、持久事实、进度与恢复 |
| [`reference/execution-lifecycle.md`](reference/execution-lifecycle.md) | 整次运行的执行就绪、freeze/run/collect 图、尝试所有权与终态、方法处置、恢复路由和阶段适配器边界 |
| [`reference/execution-evidence.md`](reference/execution-evidence.md) | 运行时结果与持久进程证据、日志引用的区别 |
| [`reference/resource-handoff.md`](reference/resource-handoff.md) | 当前逻辑资源、不可变组装交付、解析优先级、Read QC 谱系和 FOFN 边界 |
| [`reference/shared-facts.md`](reference/shared-facts.md) | 跨阶段生物学事实、基因组大小解析优先级、规划事实收集与冲突行为 |
| [`reference/recommendation-policy.md`](reference/recommendation-policy.md) | 各阶段顾问与确定性基线、模型依赖和策略证据 |
| [`reference/parameter-recommendation.md`](reference/parameter-recommendation.md) | 精确模型 DTO、schema-3 证据、稀疏响应、审批和重试语义 |
| [`reference/casepack.md`](reference/casepack.md) | Assembly 案例消费，涵盖 `recommendation-cases.v1` 交换格式、来源优先级、检索与软件解释 |
| [`reference/stage-contracts.md`](reference/stage-contracts.md) | 生物阶段输入/输出、阶段结果与方法处置、注册方法角色、QC 事实与评审触发条件 |
| [`reference/descriptors.md`](reference/descriptors.md) | 软件包与方法能力元数据 |
| [`reference/governance.md`](reference/governance.md) | 权威来源、变更控制与质量门禁政策 |
| [`reference/conformance.md`](reference/conformance.md) | 已接受设计与当前工作树之间的明确缺口 |

<a id="status-vocabulary"></a>

## 术语与状态

| 术语 | 本目录中的含义 |
|---|---|
| Coding Agent、Skill、顾问 | Coding Agent 是同机操作 CLI 的外部客户端。Skill 是随包操作说明。顾问是 Gene Agent 在运行中按策略调用的推荐组件。 |
| 规划、校验、预检 | 规划提出阶段草稿，校验检查输入和配置，启动预检检查本次运行的必要依赖。这三步均不授予执行权限。 |
| 阶段、阶段实例、方法尝试 | 阶段是注册的能力。阶段实例（occurrence）是它在冻结计划中的一次出现。方法尝试（attempt）属于某个实例。 |
| Assembly Review、评审门禁 | 前者是可重复的评估阶段。后者处理一次决策，可能由人工或已授权的规则完成。 |
| 软件知识、外置案例库 | 随 wheel 分发的软件指导与主机提供的文献案例分别记录。启用顾问并不保证使用了外置案例。 |

**已实现**表示有代码和测试依据，真实样本验收另列。**规划中**表示设计已接受、当前版本不可用。**暂缓**表示保留设计但不纳入本轮开发。**一致性欠账**表示实现或验收与契约仍有差距，关闭条件见[架构一致性](reference/conformance.md)。同页包含多种状态时，在对应小节明确标注。

更细的 `wired`、`executable`、`partial`、`placeholder` 和 `absent` 标签仅用于持续维护的 [LangGraph 实现地图](langgraph-implementation-map.md)，用于分类当前节点和方法，不替代上述三种专题/契约状态。

<a id="loading-rules"></a>

## 阅读规则

1. 从本页开始，再读系统地图理解职责，读 LangGraph 实现地图理解当前成熟度。
2. 从导航中选择受影响的子系统专题。
3. 编译了阶段或注册了描述符，不代表能力已完整可执行；检查实现地图中的节点、方法和证据。
4. 仅在当前页列出相关输入或输出关系时阅读相邻专题。
5. 需要精确字段、路径、职责或不变量时再加载参考契约。
6. 根据专题页和实现地图的“代码证据”路径核实行为声明。

维护与同步规则由[架构治理](reference/governance.md)定义。
