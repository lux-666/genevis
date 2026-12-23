<a id="system-map"></a>

# 系统全景

> **状态：** 已实现同机 CLI、TUI 和 Skill。只读规划与配置核对可用，独立模型验收仍待完成。
>
> **阅读场景：** 初次了解架构，或判断一项改动应由哪个子系统负责。
>
> **输入：** 操作者意图、已注册输入、描述符和机器配置。
>
> **下游：** [TUI 与规划](tui-and-planning.md)、[运行时编排](runtime-orchestration.md)、[方法执行](execution.md)和[数据与存储](data-and-storage.md)。
>
> **依赖契约：** [阶段契约](../reference/stage-contracts.md)、[运行数据](../reference/data-contract.md)和[架构治理](../reference/governance.md)。
>
> **代码依据：** `app/entrypoints/run.py`、`app/workflow.py`、`app/graph/builder.py`、`app/control/occurrence_settlement.py`、`app/schemas/state.py`、`app/execution/lifecycle.py`、`app/storage/paths.py`。

<a id="what-the-system-is"></a>

## 系统定位

Gene Agent 在本机协调可恢复的基因组分析。所有新运行先准备同一套输入，再进入共享启动流程。

```text
run（文件） / tui（交互草稿） / rerun-assembly（复用已有结果）
  -> manifest + RunConfig（文件或内存数据）
  -> 统一校验和规范化，满足终端条件
  -> 启动预检，冻结本次运行
  -> 父图按冻结顺序进入阶段实例
  -> 阶段按需选择方法、审批参数、执行尝试、收集证据和评审结果
  -> 阶段返回明确结果与交付声明，父图调用共享结算
  -> 进入下一实例或收尾
```

门禁等待决定时，当前阶段实例保持活动，恢复后继续处理。只有阶段返回明确结果后才结算。[评审与恢复](review-and-resume.md)

父 LangGraph 保持精简，但仍有副作用：控制器按紧凑状态路由，记录 `stage_entered`，并调用终态恢复也使用的 occurrence 结算边界。执行器拥有的权威终结器记录运行级 `session_terminal` 并投影终态报告。生物学方法选择和输出解释留在阶段子图内；进程调用留在共享执行内核内。

<a id="three-graph-scales"></a>

## 三个图层级

| 层级 | 所有者 | 职责 |
|---|---|---|
| 父图 | `app/graph/`、`app/workflow.py` | 分发当前冻结 occurrence，为其明确结果调用共享结算，并约束终态边界 |
| 阶段子图 | `app/stages/<stage>/` | 解析输入、选择和准备方法、收集输出、评审，并在适用时提交逻辑资源 |
| 方法生命周期 | `app/execution/` 与阶段适配器 | 持久化一次精确尝试，每次状态转换至多运行一个待执行进程，发布证据后返回阶段收集逻辑 |

阶段共享边界术语，不强制共享内部拓扑。只注册资产的阶段，不应被描述成具有参数化 AutoHiC 尝试的全部节点。

<a id="module-ownership"></a>

## 模块职责

| 模块 | 所有职责 |
|---|---|
| `app/entrypoints/` | 公共结构化 `run` CLI、可选可变 TUI/规划界面、共享整次运行冻结交接、租约范围内的 inspect/review/resume 入口、尽力提供的终态展示 |
| `app/workflow.py`、`app/graph/` | 阶段注册与默认规划、冻结 occurrence 路由、checkpointer 构造、控制器调用生命周期边界 |
| `app/domains/` | 不依赖阶段的生物学规则、无工作流副作用的共享类型化输入解释 |
| `app/stages/` | 编译后的生物学子图、方法路由、命令准备、结果收集、评审、资源提交 |
| `app/llm/` | 严格的模型 DTO 渲染、调用、响应结构解析；不拥有审批、路由或持久化 |
| `app/schemas/` | 跨模块的状态、计划、描述符、产物、执行和 manifest 契约 |
| `app/execution/` | 尝试冻结/执行/收集内核、Runner 边界、环境选择和持久化进程证据 |
| `app/storage/` | 运行目录、不可变发布与索引、Ledger、冻结输入、持久证据记录 |
| `app/review/` | 门禁声明、允许的决策、occurrence 校验、超时请求规范化、不可变请求/意图/应用记录，以及注册的类型化 prepare/apply 分发 |
| `app/control/` | 共享 occurrence 结算、进度与 review 投影、租约校验后的恢复事务协调、inspect、权威终结、生命周期恢复 |
| `app/reports/` | 尽力生成操作者状态与会话轨迹投影，不拥有控制或恢复权威 |

模块通过类型契约和引用连接。目录顺序不表示流水线；任何模块都不得私设一套机制替代上述责任所有者。

<a id="durable-fact-owners"></a>

## 持久事实的所有者

checkpoint 是恢复游标，不是工作流数据库。当前逻辑文件通过 `resource_refs` 传递；原始输入身份属于资产注册表；不可变正文与输出文件属于产物；产物索引证明身份和字节；Ledger 记录因果事件及 occurrence/method/attempt 与规范会话终态单例。组装交付历史是绑定 occurrence 的 Ledger 事实，不是可变资源标签。共享 review 状态投影决定当前能否提交决策，或必须先恢复已有意图。会话进度和轨迹报告供操作者查看。各生物学阶段发布的分析报告、统计数据与基础图按阶段产物登记。新增事实的归属见[数据与存储](data-and-storage.md)。

<a id="current-product-boundary"></a>

## 当前产品边界

[阶段能力总表](../langgraph-implementation-map.md#stage-capabilities)列出已注册阶段、支持范围和验证缺口。注册顺序用于展示，运行顺序只取自[冻结步骤](../reference/data-contract.md#2-product-decisions)。各阶段支持的输入、可选评估和交付关系由[阶段契约](../reference/stage-contracts.md)定义。

<a id="local-cli-agents"></a>

### 操作入口与分析交付

| 使用场景 | 操作方式 |
|---|---|
| 熟练用户和批量任务 | 直接用 `gene-agent run` 提交 manifest 与 RunConfig，无需额外确认。 |
| 需要交互填写配置 | `gene-agent tui` 负责采集和确认，首次生成阶段草稿需要 LLM。 |
| 使用同机 Coding Agent | 用户说明目录和目标，Coding Agent 依据匹配版本的 [Skill](../../../skills/gene-agent/SKILL.md) 调用公开 CLI。在授权范围内自主执行，涉及输入、执行范围和资源授权的变更交给用户决定。 |

本轮只支持同机调用。生产方法以本地子进程执行，不引入远程控制或 MCP 服务。wheel 提供阶段、方法、校验和执行能力。主机提供工具、数据库和可选的外置案例库。Skill 说明操作顺序、必填信息、决策边界和结果查找方式。

同机客户端通过匹配版本的 Skill 使用[只读规划与授权](tui-and-planning.md#readonly-plan)和[公开机器接口](runtime-orchestration.md#public-entry-boundary)，按[独立黑盒验收](../reference/conformance.md#agent-black-box)验证。

<a id="custom-figures"></a>

#### 结果定位与自定义绘图

用户可以直接给 Coding Agent 一篇论文，要求“用我这次的结果画一张类似 Fig. 2 的图”，无需指定阶段、文件或图型。Coding Agent 先结合图注理解各面板要表达的关系，区分用户希望借鉴的版式和需要用自己数据表达的内容，再根据观测对象、分组、单位和计算口径寻找数据。论文中的数值只在用户明确要求对照时使用。

一张图、甚至同一个面板都可以组合多个步骤的产物。阶段和步骤 ID 用来定位数据、核对来源。组合前须确认样本、组装版本和观测粒度相符。可以从已有数据推导的量按需计算并注明口径。缺少测量时，先完成有数据支持的部分，说明缺项和对图意的影响。Coding Agent 自行选择工具、编写代码并检查成图。

Gene Agent 负责生物学计算和结果交付。外部客户端应能仅凭[随包的结果查找说明](../../../skills/gene-agent/references/stage-results.md)、公开 CLI 和已发布产物找到数据，核对其含义、单位、统计口径与来源，无需阅读源码。先用 `inspect --json` 核实会话和实际交付，按需通过步骤 ID 和产物类型查[产物索引](../reference/data-contract.md#8-artifact-index)，区分重复阶段、候选与采纳结果。

用户也可以点名查看某一步。例如只跑到 [Assembly](../reference/stage-contracts.md#4-assembly) 时，Coding Agent 可直接读取主 FASTA 和同一候选的原生产物。查看已有结果无需追加阶段、提供物种名或配置数据库。只有图意或用户问题涉及近缘比较时，才需要查找相应的 [Assembly Review](../reference/stage-contracts.md#6-assembly-review) 比较数据。

基础图供人快速查看。自定义绘图复用同一批已登记产物，字段说明随产物契约维护，Skill 只指明如何查找。项目不另建绘图数据副本或索引，不维护推荐图型、论文模板或绘图配方，也不依赖特定的外部绘图 Skill。

#### 跨运行分析的边界

`inspect --json` 提供单次会话的状态、证据引用和已核验交付。需要报告时再用 `inspect --trace`。用户可按需复用结果。项目内部的[推荐效果对照](../reference/conformance.md#assembly-parameter-evaluation)由开发者单独组织，分组、配置和评判口径不进入用户 Skill、模板或规划提问。评审与交付只维护一套产物身份。[证据与限制](../reference/stage-contracts.md#质量警告与交付归因)

<a id="navigate-by-edge"></a>

## 按连接关系导航

- 用户请求、计划编辑、整次运行冻结：[TUI 与规划](tui-and-planning.md)。
- 父图路由、阶段进入、终态行为：[运行时编排](runtime-orchestration.md)。
- 冻结命令与进程证据：[方法执行](execution.md)。
- 人工阻塞与持久恢复：[评审与恢复](review-and-resume.md)。
- 精确契约：沿主题页明确列出的参考链接阅读。
- 从 clean 长读段或已有组装进入：[TUI 中途阶段入口](tui-midstage-entry.md)。
- 已知差距：[架构一致性](../reference/conformance.md)。
