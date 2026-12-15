<a id="architecture-conformance"></a>

# 架构一致性

本页记录已接受架构与当前工作树之间的已知差异。它不是兼容性契约，也不削弱负责该主题的参考规范。

> **状态：** 一致性欠账
>
> **阅读场景：** 设计声明与当前代码看似不一致时。
>
> **来源：** 架构审查与仓库验证。
>
> **下游：** 关闭所列缺口的范围明确的实现工作。
>
> **相关主题：** [数据与存储](../topics/data-and-storage.md)、[执行](../topics/execution.md)、[运行时编排](../topics/runtime-orchestration.md)、[Bootstrap](../topics/bootstrap.md)。
>
> **代码依据：** 每一项均列出现有证据路径。

<a id="open-gaps"></a>

## 未关闭缺口

阶段工具、已实现能力与待实现设计集中维护在[阶段总表](../langgraph-implementation-map.md#stage-capabilities)。本页记录具体的能力缺口及关闭条件，不维护样本运行历史。GapCloser、T2T、Base Polish 的代码实现与真实工具适用边界分别说明；工具退出成功、无候选保留源不等于质量改善。Assembly 各方法及 Dedup 的方法覆盖见[实现地图](../langgraph-implementation-map.md#assembly-dedup-validation-map)。

### 本机 CLI 的只读规划与机器响应

a6 已分发 CLI、操作 Skill 和模板，已具备草稿校验、共享启动与状态查询。下一版先验收[规划输入与候选探测](../topics/tui-and-planning.md#readonly-plan)和[版本化响应](data-contract.md#cli-plan-response)，随后让同版本 Skill 调用通过验收的接口。仓库内的现有操作说明及安装包示例应只使用该版本实际提供的命令。

| 验收场景 | 可观察结果 |
|---|---|
| 原始 HiFi 到 `assembly_dedup` | Read QC → 按基因组大小先验决定是否需要 Genome Survey → Assembly → Dedup。最后一步是指定终点，组装方法待上游证据确认。 |
| 已有组装 FASTA 到同一终点 | 注册外部组装，沿兼容路线进入 Dedup，输出保留外部来源；不重跑 Assembly。 |
| 目录包含原始 reads 和已有组装，两者均可作为起点 | 返回 `clarification_required`，agent 询问采用哪个起点。确认前没有启动记录。 |
| 一个兼容候选在目标 Conda 环境中无法执行 | 即使 shell 能定位工具文件，也报告对应候选不可用并说明环境原因；展示其余候选。必要阶段全部可行候选均不可用时返回 `blocked`。 |

CLI 契约测试从 stdout 解析单个 JSON 并校验 schema、状态与退出码，包含无效 manifest、探测失败和只读路径。校验与规划均不冻结会话或处理样本。让环境在规划成功后发生变化，验证正式启动仍在冻结前发现错误。帮助示例使用实际 parser 验证。

独立分发验收在检出目录外运行已安装的 wheel 与匹配的 Skill。让 Codex 分别处理上表前三种用户请求，记录调用轨迹、澄清问题、是否遵守授权与评审等待策略，以及运行后是否从持久记录定位所采用的 FASTA 和来源。已有 alpha.5 Assembly / Dedup 批次可用于结果核对，沿用 a6 的安装与 CLI 验收。[方法验证基线](../langgraph-implementation-map.md#assembly-dedup-validation-map) · [分发验收](../../deployment/README.md)

<a id="gapcloser-representative-sample-acceptance-and-noisy-read-routes"></a>

### GapCloser 代表性样本验收与含噪读段路线

GapCloser 通过 `gapcloser.route` 选择 `hifi_no_error_correction`（PacBio HiFi）或 `ont_racon`（ONT + Racon），只消费所选平台的读段子集并校验原生产物；字段省略时保持旧的完整纯 HiFi 约束。所有路线都要求持久门禁采纳（人工或零等待自动，遵循[等待模式矩阵](../topics/review-and-resume.md#foreground-review-policy)）。选定 ONT 路线时，GapCloser 方法环境的条件预检还必须找到 Racon。测试使用 fixture 可执行文件覆盖共享生命周期，并提供可选真实二进制合成缺口检查；两者都不是代表性生物样本，也不能证明共识准确性改善。Base Polish 在下方有独立的平台选择契约。

- 当前证据：`app/stages/gapcloser/`、`tests/test_gapcloser.py`。
- 契约所有者：[GapCloser](stage-contracts.md#8-gapcloser)。
- 关闭条件：在已配置主机上分别运行代表性 scaffold/HiFi 与 scaffold/ONT 数据集，检查 gap-detail 报告，独立评估质量，并记录采用来源和决定。这里的 fixture 或合成缺口测试不代替真实工具/样本验收。

<a id="base-polish-representative-sample-acceptance-and-independent-accuracy"></a>

### Base Polish 代表性样本验收与独立准确性

`base_polish.read_platform` 选择 `pacbio_hifi` 或 `ont` 子集，分别使用 minimap2 `map-hifi` 或 `map-ont` 与 Racon；字段省略时保持旧的完整纯 HiFi 约束。成对前后比对证据、持久门禁采纳/源保留以及最终成对 QUAST/BUSCO 评估已实现。fixture 可执行测试证明进程契约，不证明生物学正确性。同一批用于校正的读段不能建立独立共识 QV。

- 当前证据：`app/stages/base_polish/`、`tests/test_base_polish.py`、`app/diagnostics/route_acceptance.py`。
- 契约所有者：[Base Polish](stage-contracts.md#10-base-polish)。
- 关闭条件：先为每个选定平台运行真实 Racon/minimap2 冒烟和从已有组装开始的独立 Base Polish 切片，比较两个候选并记录采纳或保留；底层通过后，再按[验收顺序](../../user_guide/run-and-recovery.md#acceptance-order-code-tests-before-real-end-to-end-runs)执行完整工作流。若无独立真值数据支持，独立准确性仍未测量。开发主机缺少工具是部署前置条件，不是方法代码缺陷。

### T2T 构建与验证的工程边界

当前代码已把 POA 构建和完整候选回贴纳入同一个冻结方法生命周期，保存来源、计算预算、版本和哈希绑定。工程回归覆盖产物结构、错误传播、恢复与采纳。诊断记录、方法适用性和重试必须说明新增证据已经落地。方法切换在只有一种适用注册方法时拒绝。代表输入对照不是独立方法；部分候选重新验证和旧 checkpoint 迁移仍未实现。具体行为由[阶段契约](stage-contracts.md#9-t2t-finishing)拥有，不另建控制路径。

- 当前证据：`app/stages/t2t/{algorithms,reconstruction,script,nodes,review}.py`、`tests/test_t2t.py`、`tests/test_t2t_output_contract.py`。
- 后续范围：另行明确方法切换及验证契约后再实现；不得把工程回归通过等同于结果质量已验证。

<a id="assembly-software-explanation-coverage"></a>

### Assembly 软件解释覆盖

单一 Assembly 消费者、跨方法检索和冻结的方法/参数基础已实现。来源设置独立保留，不受目标 L2 键影响。解释来自可执行目录及 hifiasm、Flye、NextDenovo 的机制指导；新增指导引用官方说明且在目标方法参数请求中冻结。尚未覆盖全部外部/历史设置或版本交互；无法解释的设置保留为未知。

- 当前证据：`app/domains/assembly/software_knowledge.py`、`method_guidance.py`、`app/knowledge/assembly_retrieval.py`。
- 契约所有者：[Assembly 案例消费](casepack.md)。
- 关闭条件：为真实案例库中遇到的设置补充经引用的机制/版本指导，超出当前目录的覆盖范围。这是内容覆盖，不是第二消费者，也不要求将外部设置翻译成可执行参数。Hi-C/T2T 工作流及推荐器已实现；待补的是对应案例与文献方法知识覆盖。

<a id="assembly-corpus-handoff-and-measured-recommendation-coverage"></a>

### Assembly 案例交接与已测推荐覆盖

部分读段观测仍缺少处理状态绑定。它们仍可作为上下文读取，但不能与运行时 raw/filtered 观测做数值匹配。不要通过把 unknown 当通配符或从标签推断状态来关闭缺口。跨方法 NextDenovo 测试使用合成 fixture，证明接线与原生设置保留，不证明真实案例库覆盖或生物学收益。

- 当前证据：`app/knowledge/assembly_cases.py`、`tests/test_assembly_case_consumption.py` 及 Git 忽略的本地 `descriptors/knowledge_packs/assembly/cases/`。
- 契约所有者：[Assembly 案例消费](casepack.md)。
- 关闭条件：为已交付案例补齐经来源核验的状态绑定，验证软件包和实际外部工具检索在方法与参数请求中的表现，再将推荐结果与软件测试分开测量。案例库维护以案例文件本身为准。

<a id="assembly-parameter-evaluation"></a>

### Assembly 参数推荐的真实效果与配对消融

现有基线可以验证空 L2 参数的冻结与执行。推荐对真实样本的增量收益仍待验证。按下表收集证据，作业终态、冻结命令和测量结果保存在各自的运行产物中。[参数顾问契约](recommendation-policy.md#parameter-advisor)

| 核查 | 完成条件 |
|---|---|
| Hifiasm 参数是否生效 | 记录实际执行节点的版本与二进制哈希，用冻结命令核对 HiFi、ONT 的组装路径。对 `--low-het` 分别核查参数解析与算法使用位置。单参数开关对照须隔离缓存，比较主产物。 |
| 三个 ONT 样本的有效覆盖度 | 对白符跳虫、辐射小鬼伞和黑腹果蝇各自实际进入组装的 FASTQ，固定剪切、质量过滤条件，一次扫描统计 1、5、10 kb 下的保留 reads、碱基数与相对 1 kb 的碱基保留率。用保留碱基数除以有来源的单倍体基因组大小估算覆盖度，单独核实果蝇运行所用 54.8 Mb 先验。 |
| 六组实验的参数消融 | 完成三物种各一组 HiFi 和 ONT 实验并核对终态、QUAST/BUSCO 和候选产物。每组配对运行 `assembly.parameter_advisor = deterministic_baseline`，固定实际组装器、输入、先验、线程、工具与评估版本。逐对报告质量差值和成本。 |

若配对结果出现可诊断的差异，再检验[Assembly 内部迭代](../topics/review-and-resume.md#assembly-quality-retry)。规则搜索与 LLM 从同一首轮候选开始，使用相同证据、可调参数范围、候选和失败重试额度、线程及核时上限。双方均可提前停止。共享首轮给双方记同样的成本。实验按分配核数乘实际运行时长统计组装、失败恢复和评估成本，启动前检查余量并按剩余时间限制本机子进程。记录墙钟时间、决策理由、预期和实测差值、最终采纳及总核时。保留首轮且达到质量目标也算有效决策。

### Assembly 内部迭代的实现验收

现有 Assembly 只有执行失败重试。实现[候选与失败重试预算](stage-contracts.md#assembly-attempt-budget)时，复用 `app/stages/assembly/parameters/workflow.py` 的尝试链、`app/stages/quast.py` 的报告校验和 `app/llm/transaction.py` 的响应恢复。参考 `tests/test_dedup_recommendation_loop.py` 验证历史候选与审批，重点补齐下列场景。

| 场景 | 验收结果 |
|---|---|
| 单轮与多轮 | 旧配置与显式单轮的执行、失败恢复及依赖一致。多轮可在无参考 FASTA、无外部 Review 的计划中运行，选定方法和输入保持一致。 |
| 提前停止、参数重复、候选额度耗尽 | 仅继续时调用参数顾问。每轮只产生一份采纳或重跑请求。核对有效参数去重、跨轮共享的失败重试额度及历史候选交付。 |
| 人工、零等待与倒计时 | 分别验证人工确认、自动执行有效决定、人工接管及超时行为。零等待仍调用 Reviewer。 |
| 模型失败与恢复 | 两次模型调用分别注入失败，零等待也须暂停。恢复仅重试失败调用。审批或执行已完成时回放证据，核对启动次数、额度和最终交付。 |
| 工具异常与产物保留 | 组装失败、QUAST 预检后损坏、报告无效分别验证。核对评估独立重试、缺测标记、历史候选哈希及日志。外部 Review 只复用与目标及评估条件匹配的完整报告。 |

<a id="dedup-advisor-real-tool-acceptance"></a>

### Dedup 顾问真实工具验收

结构化推荐和有界 purge_dups/QUAST 评审循环已实现。聚焦图测试覆盖三次 purge 尝试、四次累积 QUAST 评估/模型请求、响应恢复与评审期间早先文件不变、冻结原始草稿输入，以及采纳首个候选。父图 fixture 测试另覆盖 read_depth/self_alignment 两条路径的 SQLite 关闭重开、CLI 恢复、两轮 purge 后采纳早先候选或保留源；最终选择不重复执行工具。外部注册组装可绑定本次长读段为深度比对证据，不能将这些读段推断为原始组装来源。fixture 检查不能证明真实工具的生物学质量，也不能证明服务器分离进程验收。

- 当前证据：`app/stages/assembly_dedup/`、`tests/test_dedup_recommendation_loop.py`、`tests/test_assembly_dedup_parent_recovery.py`。
- 契约所有者：[Assembly Dedup](stage-contracts.md#5-assembly-dedup)。
- 关闭条件：使用真实工具验证隔离阶段，包括分离进程恢复，并在声称代表性样本验收前保留验收证据。

<a id="five-stage-real-tool-contig-acceptance-is-not-automated"></a>

### 五阶段真实工具 contig 验收尚未自动化

五阶段原始读段 contig 路径已有聚焦单元和集成覆盖，包括整图生命周期测试，但尚无一次自动验收运行在代表性输入上通过规范完成流程调用真实 SeqKit、Jellyfish、GenomeScope2、所选组装器、purge_dups、QUAST、BUSCO 和配置的 LLM 端点。多数方法测试使用 fixture、stub 或修补外部边界隔离阶段。现有真实工具 Read QC 冒烟不能关闭整条路径缺口。

操作者报告完成了一次真实五阶段运行。请用 `route_acceptance --run-dir PATH` 复用并审计其保留证据；本检出中没有捆绑自动数据集/测试框架，不等于服务器执行未发生。验收器读取冻结 RunConfig，并通过 `workflow_steps_from_run_config` 投影精确的线性 occurrence 顺序：Inventory 隐式首步，单个 QC/Survey、Assembly 和重复 stage 均保留，不去重。`--compare-hic-execution-from PATH` 只对 `Inventory → hic_scaffolding` 的独立 Hi-C 切片有效。这些条目不能证明对应服务器真实工具运行已通过。

`server_check.sh` 证明固定主机工具/包/数据库闭包，`server_test.sh` 是回归入口，不是全流程生物学执行证据。普通回归排除显式标记的真实工具检查（包括 SeqKit 和 hifiasm CLI 验证），且测试收集期间不探测工具。这两个脚本通过都不能证明 contig 运行成功。

论文公开数据评估流程及 RunConfig 的唯一来源约束见[运行与恢复](../../user_guide/run-and-recovery.md#public-data-comparison)。

- 当前证据：`tests/test_read_qc.py`、`tests/test_genome_survey.py`、`tests/test_assembly.py`、`tests/test_assembly_dedup.py`、`tests/test_assembly_review.py`、`scripts/server_check.sh`、`scripts/server_test.sh`、`app/diagnostics/route_acceptance.py`、`tests/test_route_acceptance.py`。
- 契约所有者：[阶段契约](stage-contracts.md)与[部署边界](../../deployment/README.md)。
- 关闭条件：审计保留的真实运行证据，补齐已证明的代码测试缺口并隔离真实工具测试。仅为尚未证明的方法/分支增加小数据真实工具覆盖；使用规范模板和 `gene-agent run`，不要建立第二执行框架。QC/Survey 计划不要求 `final_assembly`；已有组装消费者仍检查 Inventory 的已验证源，组装阶段仍检查前一交付的输入和自身交接。最终 Review 按绑定 producer 决定是否检查 Base Polish pair。可复现服务器验收应保留可追溯输入/工具身份，并通过分离检查得到冻结计划的规范完成终态和 occurrence 证据；验收退出 0 仅证明执行证据完整，生物学质量另行比较。聚焦 stub 测试不满足条件。Hi-C 与 finishing 阶段在全流程验收前先作为独立切片；单一操作者顺序由[运行与恢复](../../user_guide/run-and-recovery.md#acceptance-order-code-tests-before-real-end-to-end-runs)拥有。

<a id="autohic-resource-recovery-gap"></a>

### AutoHiC 资源失败传播与子阶段恢复

人工 FASTA 作为新候选在同一会话采用并接续下游已经实现，见[人工接续契约](stage-contracts.md#7-hi-c-scaffolding)。本项缺口指原 AutoHiC 工具尝试内部的恢复与资源管理。

正式 wrapper 调用完整上游入口，尚无 Juicer/3D-DNA 子阶段 checkpoint/import、依赖校验后的自动中间文件回收或峰值磁盘预算。嵌套脚本吞掉失败时，仅靠外层退出码不能判成功；磁盘耗尽还可能截断 Ledger，已有记录不能靠手工补一条成功来恢复。`scripts/autohic/` 提供独立恢复；正式 wrapper 已通过冻结的 `app/execution/autohic_runtime.py` 接入共享 CUDA→CPU 设备策略，尚待目标主机实际验收，也未实现冻结尝试的合法产物导入。染色体分配已有可显式应用的上游边界补丁和真实函数回归，见[部署指南](../../deployment/migration.md#autohic-chromosome-boundary-patch)；尚未在正式主机就绪检查中强制验证其修复版本。不能只凭上游退出零放行无效布局。

- 当前证据：`app/stages/hic_scaffolding/method_application/autohic.py`、`app/execution/method_runner.py`、`app/storage/ledger.py`、`scripts/autohic/`、`tests/test_autohic_recovery_tools.py`。外部依赖的检查位置是 AutoHiC `autohic.py` 的 subprocess 返回值和 `src/common/run.sh` 的嵌套命令。
- 契约所有者：[AutoHiC](../topics/autohic.md#resource-failure-and-external-recovery)、[方法执行生命周期](execution-lifecycle.md)、[运行数据](data-contract.md)。
- 关闭条件：在执行边界传播并测试嵌套工具失败；加入有依赖证明的磁盘预算/回收；定义并验证子阶段恢复和外部产物导入的尝试身份、来源与完整性；在目标主机通过正式入口验收 CUDA 算子探测和逐图 CPU 退回；验证 ENOSPC 时持久记录完整或明确拒绝损坏记录。以上必须通过正式 Gene Agent 路径验收，外部脚本完成不关闭缺口。

<a id="update-rule"></a>

## 更新规则

每条记录都要标明接受的所有者、当前代码证据和客观关闭条件。关闭缺口的同一变更中删除对应条目。

## 零等待推进验证边界

零等待使用同一前台执行器和持久门禁事务，不需要额外编排系统。`tests/test_zero_wait_review.py` 覆盖阶段图的自动批准/采用/沿用、预算、非法参数、损坏 FASTA 和评估报告，以及成功后不再调用结果顾问。完整父图跨多个阶段的零等待连续推进、进程中断后的人工恢复与真实服务器代表样本仍须分别验收，阶段 fixture 不能代替这些证据。恢复不重建自动倒计时，属于当前明确限制。
