<a id="architecture-governance"></a>

# 架构治理

> **状态：** 已实施的政策；实际门禁是否通过，以对应版本的命令结果为准，尚未关闭的差异见[架构一致性缺口](conformance.md)。
>
> **何时阅读：** 修改架构职责、文档、描述符、评审政策或仓库级门禁时。
>
> **来源：** 已接受的项目设计和当前工程政策。
>
> **作用对象：** 所有架构与实现变更。
>
> **相关契约：** [描述符](descriptors.md)、[运行数据](data-contract.md)、[阶段契约](stage-contracts.md)。
>
> **代码证据：** `pyproject.toml`、各契约列出的实现模块以及与变更边界相关的测试。

本页描述协调者如何推进 Gene Agent 工作。协调者无需亲自编写每个方法，主要职责是维护架构、契约、实施顺序、审查质量和清晰的交接。

<a id="coordinator-role"></a>

## 协调者职责

协调者负责：

- 遵循用户直接指令，维护本页定义的仓库工程政策。
- 在大型实现工作之前更新架构文档。
- 将大型工作拆分为可测试、退出条件明确的切片。
- 保持 state、Ledger、Artifact、Runner、review 和 descriptor 各自的边界。

应避免：

- 在描述符、输入、输出、评审规则和产物契约尚不清晰时实现重型生信方法。
- 将 `rna_agent` 的 `integration`、`annotation`、`benchmark` 等业务术语搬入基因组代码，除非确属通用概念。
- 将 FASTQ/FASTA 内容、大型报告、生成脚本或命令日志放进 LangGraph state。
- 为每个生物工具创建父图边。
- 让运行时 LLM 生成并控制路由、checkpoint、Ledger 或生命周期核心逻辑。

<a id="sources-of-truth"></a>

## 权威来源

不要将设计权威、当前实现、生物学依据和协调规程强行排成一条优先级链：

- 用户直接指令约束当前任务。
- `docs/architecture/` 下已接受的专题和参考契约约束预期跨领域行为；`docs/architecture/README.md` 将读者导航到各边界的唯一权威。
- 参考文档定义精确 schema、规范数组、默认值和生命周期不变量。专题只解释流程和关系，应链接到权威文档，不复制第二份规范契约。
- `docs/architecture/reference/stage-contracts.md` 和 `docs/architecture/reference/descriptors.md` 定义稳定的领域边界。
- 代码和测试证明当前实现，不会静默修改已接受设计；不一致必须登记为一致性欠账。
- 本页是仓库内部工程规程的唯一权威。流程规则不能静默改写其他架构契约定义的产品行为。

<a id="change-control"></a>

## 变更控制

每次非简单变更应：

1. 确认唯一架构权威、假设和成功条件。先核对现有命令、数据契约和组件能否承载需求。新增入口或持久实体时，在所属契约说明现有边界缺少的能力、复用范围与验证依据。
2. 涉及设计时，先更新并确定权威契约，再修改行为代码；用户要求设计确认时，必须确认后才实施。
3. 适用时先添加或更新针对性测试，再修改行为代码。
4. 将改动限制在已授权任务范围内。
5. 本地选跑覆盖受影响边界的测试文件或用例。跨阶段改动按实际依赖扩大范围，完整离线回归由 CI 和发布验收执行。

注释只解释不明显的理由。架构正文和 PR 描述应陈述最终行为及 diff 无法直接说明的决策，省略中间尝试、被放弃的方案和从未合并的状态。

纯文档变更运行 `pytest -q tests/test_documentation_contracts.py tests/test_project_scaffold.py`。文档测试核对引用路径、方法清单和评审门禁注册表，并检查架构正文中逐字重复的长段落。语义一致性仍需对照契约与实现复核。

<a id="repository-quality-gates"></a>

### 仓库质量门禁

CI 和发布验收使用以下仓库级门禁。

```bash
ruff format --check .
ruff check .
mypy app
pytest -q
```

`scripts/server_test.sh` 按顺序运行这些门禁，然后执行编译与 diff 检查。日常本地回归给 `python -m pytest -q` 传入相关路径或用例 ID。普通 pytest 排除 `real_tool`。安装在主机上的生物工具通过显式 `pytest -m real_tool` 选择检查。

只有命令对所述版本返回零，才能声称门禁通过。不得削弱代码测试选择或添加排除项制造通过结果。未关闭的差异记录在[架构一致性缺口](conformance.md)。

<a id="documentation-standard"></a>

## 文档标准

每项当前架构或领域契约只有一个权威文档，直接原地更新；不要向工作树增加阶段计划、实现摘要、交接快照、验收日志或重复设计说明。操作指南必须保持可执行且与当前行为一致。

对话进展、已完成任务摘要、测试日志和一次性交接放在聊天或 commit/PR 描述中，不新建 Markdown。临时文档完成用途后，将仍有效的契约或规程移入现有权威文档，删除临时文件及链接，并通过 Git 历史检索。不要建立归档目录或清理报告来保留已退役文档。`conformance.md` 只保留未解决的能力缺口、证据位置和关闭条件，不作为带日期的活动日志或本地数据清单。

审查发现编号只是在当前审查中定位问题的坐标，不是架构分类。不得创建 `F1`/`F2` 式契约、表格或导航。已接受的语义规则应进入现有权威文档；只有实际的实现与契约差异才记入 `conformance.md`，并以缺失能力或冲突表示命名，不以发现它的审查命名。操作指南和示例可概述用法，但默认值、优先级和生命周期语义应链接回权威来源。

简化工作应根据代码与调用点证据，将候选分类为精确克隆（`exact clone`）、语义重复（`semantic duplication`）、重复表示（`duplicate representation`）、死接口（`dead surface`）或有意对称（`intentional symmetry`）。优先删除多余权威来源，避免增加抽象。除非权威契约被明确修改，否则保留公共兼容接口。

当前已收敛的契约包括：`app/stages/sequences.py` 的序列语法与 IUPAC 定向、`write_normalized_fasta` 的执行输入归一化、`recover_or_invoke_response` 的不可变响应恢复顺序。已验证的读段配对和成功尝试的产物登记分别由 `_finish_hic_pairs` 和 `record_attempt_success` 统一处理。工具参数、审批、证据类型和失败恢复各有独立语义。CI 通过 `scripts/check_assembly_projection.sh --clones-only` 检查共享逻辑与评审报告代码，连续 70 个以上相同 token 的片段允许数为 0。`tests/test_simplification_contract.py` 在普通 pytest/CI 中检测去除位置与文档字符串后的大型精确函数体重复（阈值 70 个 AST 节点，允许数 0）；它不声称发现语义重复。新重复必须先做语义分类，不能盲目抽象或通过改名绕过。`tests/test_stage_boundaries.py` 约束算法/渲染层不反向依赖流程层。
