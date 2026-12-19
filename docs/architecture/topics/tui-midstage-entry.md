<a id="tui-midstage-entry"></a>

# TUI 中途阶段入口

> **状态：** 已实现；使用统一草稿、冻结和 Inventory 资源协议。
>
> **阅读场景：** 从 clean 长读段或已有组装启动 TUI 运行。
>
> **来源：** 当前 [TUI 与规划](tui-and-planning.md)边界和后端对已注册 manifest 资产的支持。
>
> **下游：** 整次运行冻结、[运行时编排](runtime-orchestration.md)、Assembly 或 Assembly Review。
>
> **依赖契约：** [阶段契约](../reference/stage-contracts.md)、[资源交接](../reference/resource-handoff.md)、[运行数据](../reference/data-contract.md)。
>
> **代码依据：** `app/schemas/tui_intake.py`、`app/entrypoints/tui_midstage.py`、`app/entrypoints/tui_intake.py`、`app/schemas/manifest.py`、`app/stages/inventory/`；`tests/test_tui_midstage.py` 验证采集、恢复、修订、冻结和资源注册。

<a id="accepted-entry-modes"></a>

## 已接受的入口模式

| 入口模式 | TUI 事实 | Manifest 资产 | 推荐的首个分析阶段 |
|---|---|---|---|
| `raw_reads` | HiFi/ONT、配对短 DNA/Hi-C、Trio 父母材料 | 按确认角色登记 | 根据材料和目标规划 QC/Survey 或组装 |
| `clean_long_reads` | 一个或多个 clean 长读段文件，及明确的 `ont` 或 `pacbio_hifi` 平台 | `clean_long_reads` | `assembly` |
| `existing_assembly` | 恰好一个可读的组装 FASTA | `assembly_fasta_registered` | `assembly_review` |

类型化 `entry_mode` 决定采集问题。clean 读段事实记录文件及平台；已有组装事实限制为一个文件。两者均通过标准 manifest 冻结，由 Inventory 注册并交付。

<a id="intended-intake-boundary"></a>

## 输入边界

明确表述才选择中途阶段模式；泛泛的“做组装”不会触发。两类意图同时出现时，已有组装优先于 clean 读段。选定模式改变确定性需求队列：

- 原始模式保留现有 HiFi/ONT/Hi-C 问题。
- clean 模式仅询问 clean 读段、平台和必要规划事实，例如操作者估计的基因组大小。
- 已有组装模式询问一个组装 FASTA，以及 Assembly Review 所需物种。

路径始终是用户明确提供的文件。TUI 不扫描目录、不按文件名猜 ONT/HiFi、不从多个组装中代选，也不创建任意阶段导入器。非法、不可读、逻辑空、歧义或多个组装输入保持未解决。采集时检查压缩内容和 FASTA/FASTQ 起始标记，完整序列有效性由消费阶段验证。

<a id="planning-and-freeze"></a>

## 规划与冻结

入口模式与已确认的资产保存在可变草稿中，确认后生成标准 manifest。表中的推荐起点只用于采集和规划。[默认推荐与指定终点](../reference/stage-contracts.md#shared-stage-shape)不改变用户确认的阶段顺序。

中途入口同样通过[共享启动](runtime-orchestration.md#unified-interactive-execution)冻结。Inventory 注册已有组装或 clean 读段，随后各阶段按[资源交接契约](../reference/resource-handoff.md)解析输入。文件启动无需先构造 TUI 入口模式。

<a id="completion-boundary"></a>

## 恢复和修订

未完成采集的草稿可保存并恢复。修改目标重新计算需求队列；入口材料可显式替换，替换后清空规划结果。新建 rerun 草稿仅复用相同入口模式且重新通过文件检查的材料，失效路径重新询问。模型不能把普通组装目标变成已有组装入口，原始读段事实也不会自动解释为已清洗读段。
