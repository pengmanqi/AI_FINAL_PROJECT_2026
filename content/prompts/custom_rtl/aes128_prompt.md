# RTL 生成 Prompt：`seq1011` 重叠序列检测器（ready-valid 流式，单 module，同步复位）

## 0. 交付物与输出格式

请生成**一个** SystemVerilog 源文件，其中只包含**一个** `module seq1011`，实现允许重叠的 `1011` 序列检测器。

**禁止**：例化任何其他模块（含自身）、`include`、`$readmemh`、外部文件、IP、DPI、class、interface、动态数组、assertion、`initial` 块。

**输出格式**：仅输出一个 ```systemverilog 代码块，其中包含完整可综合的 `seq1011` 模块；不要输出分析、解释、测试平台、多个候选实现或其他代码块。可在代码中用简短注释标注关键设计决策（状态编码、输出寄存策略、复位处理）。

## 1. 接口契约（必须逐字一致，不得改名/改位宽/改方向，不得增加端口）

```systemverilog
module seq1011 (
    input  logic clk,
    input  logic rst_n,
    input  logic in_valid,
    output logic in_ready,
    input  logic in_bit,
    output logic out_valid,
    input  logic out_ready,
    output logic match
);
```

**端口驱动强制要求**：`in_ready`、`out_valid`、`match` 三个输出端口必须被明确驱动（不得只有内部寄存器而没有连接到输出端口）。生成后逐项确认这三个端口在模块内均有赋值来源。

## 2. 功能定义（允许重叠的 `1011` 检测）

- 仅在 `in_valid && in_ready` 的 `clk` 上升沿接收一个串行输入 bit（记为“已接收 bit”）。
- 若刚接收的 bit 使**最近四个已接收 bit** 恰为 `1011`（按接收时间先后，最旧→最新），则该 bit 对应的 `match` 为 1；否则为 0。
- **重叠**：检测到 `1011` 后，其末尾的 `1` 可作为下一次匹配的起始位继续参与匹配（例如输入 `1011011` 对应输出 `0001001`）。
- 每笔已接收输入**恰好产生一笔输出**，不丢失、不重复、不重排。
- 实现必须对任意输入序列通用，**不得对测试向量硬编码**。

**参考行为（必须满足）**：输入序列 `1011011`（7 个 bit）对应输出 `0001001`（7 个 bit，逐 bit 对齐）。

## 3. 握手与复位时序（必须严格满足，最高优先级）

1. **输入握手**：`in_valid && in_ready` 在 `clk` 上升沿成立时，该沿接收 `in_bit`。`in_ready` 表示模块可接收新 bit。
2. **输出握手**：`out_valid && out_ready` 的 `clk` 上升沿完成一次输出传输。
3. **输出保持**：`out_valid=1 && out_ready=0` 时，`out_valid` 与 `match` 必须保持稳定（不得改变、不得撤销），直到被 `out_ready` 接收。
4. **延迟上限（关键回归约束，历史失败点）**：无反压时，输入于上升沿 `N` 被接收，其结果必须在 `N+1` 沿之后以 `out_valid=1` 可见（即从接收沿到对应 `out_valid` 可见沿，最多 1 个时钟周期）。**明确禁止组合直通**：接收沿 `N` 之后、`N+1` 沿到来之前，`out_valid` 必须保持为 0；`out_valid` 只能在 `N+1` 沿之后才置 1。历史运行出现 `one_cycle_latency_no_early_output` 与 `match_latency_0` 失败（`expected out_valid=0, got 1`），说明存在组合直通或提前置位，必须由寄存器驱动 `out_valid`/`match`，且 `out_valid` 的置位只发生在接收沿之后的下一拍。无反压时允许每周期接收和输出一笔（满吞吐）。
5. **复位**：`rst_n` 是**同步低有效复位**，只在 `clk` 上升沿生效。`rst_n` 在两个上升沿之间变化时，寄存器输出必须保持原值（历史 `synchronous_reset_midcycle` 失败：`output changed before reset clock edge`，说明存在异步复位或组合复位路径，必须消除）；在上升沿采样到 `rst_n=0` 时，清空检测历史与所有在途输出，并令 `out_valid=0`。
6. **时序块只能以 `posedge clk` 作为敏感事件**，禁止 `posedge clk or negedge rst_n` 等异步复位写法；复位判断必须写在 `always @(posedge clk)` 块内部，作为 `if (!rst_n)` 分支。

## 4. 关键设计约束（可检查判据）

- **状态机**：使用 Moore/Mealy 均可，但必须满足第 3 节延迟上限（无反压时每周期一笔）。推荐用 4 状态（匹配前缀长度 0/1/2/3）或等价移位寄存器实现；状态转移必须正确处理重叠（`1011` 匹配后回到“已匹配 `1`”的前缀状态，而非回到初始态）。
- **输出寄存（关键回归约束）**：`out_valid` 与 `match` 必须由寄存器驱动（不得组合直通），以满足“`out_valid=1 && out_ready=0` 时保持稳定”以及“接收沿后一拍才可见”的要求。历史 `backpressure_hold` 失败（`out_valid or match changed while out_ready=0`）说明输出未寄存或反压时被覆盖，必须由寄存器保持。
- **反压处理**：当 `out_valid=1 && out_ready=0` 时，`in_ready` 必须为 0（不得接收新 bit 覆盖未取走的输出），保证不丢失输出。当 `out_valid=0` 或 `out_ready=1` 时，`in_ready` 可为 1（满吞吐）。
- **复位后首拍**：复位释放后的第一个上升沿，`out_valid=0`、`in_ready=1`（可立即接收）。
- **组合逻辑完整赋值**，避免 latch；时序寄存器只用非阻塞赋值。
- **禁止**：为降低面积/功耗而删减功能、改变时钟条件、跳过任何功能测试、违反延迟上限或改变握手协议。

## 5. 可综合性与工具约束

- 功能 TB 使用 `iverilog -g2012` 编译，生成的 RTL 必须能直接被 iverilog 编译通过。
- 面积/功耗 metric 使用 Yosys 映射到课程标准单元库。请使用其支持的 Verilog-2005/有限 SystemVerilog 子集：`logic`、`always_ff`、`always_comb`、`typedef enum`、`localparam`、`function` 均可用。
- **Yosys 前端语法兼容性（关键回归约束）**：历史运行出现 `ERROR: syntax error, unexpected TOK_LOGIC`，说明 Yosys 前端在**函数返回类型/函数参数/局部变量声明**等位置对 `logic` 关键字支持不完整。为规避该问题，请遵守以下硬性规则：
  - **`function` 的返回类型与参数类型一律使用 `reg` / `input reg` / `output reg` 或显式位宽 `[7:0]` 等 Verilog-2005 写法，禁止在 `function` 声明内部使用 `logic` 关键字**。
  - **`function` 内部局部变量**使用 `reg` 声明，不使用 `logic`。
  - 模块端口与模块级信号可以使用 `logic`（Spec 允许），但若综合仍报 `TOK_LOGIC`，请将**全部** `logic` 替换为 `reg`（时序/组合寄存器）或 `wire`（连线），保持功能不变。
  - 不使用 `always_ff` / `always_comb` 之外的 SystemVerilog 独有语法糖；若 Yosys 报错，退化为 `always @(posedge clk)` / `always @(*)`。
- **已知 Yosys 前端限制**：**函数内部不要使用 SystemVerilog 的 `return`**，请用 Verilog-2005 风格在函数体内给函数名赋值；避免动态数组、class、interface、assertion、`$readmemh` 等综合不支持的写法。
- **常量声明**：一律用 `localparam [W-1:0] NAME = ...` 显式定宽无符号（避免 `localparam logic` 触发前端问题）；不使用未定宽常量或有符号隐式转换。
- 生成后自查：`iverilog -g2012 -Wall` 编译无 signed/width 警告；Yosys 前端解析无 `TOK_LOGIC` 类语法错误。

## 6. 面积/功耗实现约束（可测量，不得通过删减功能降低指标）

请在内部按顺序完成以下面积优化思维链推导（不要把推导过程输出到最终回答中），并在代码注释中标注最终选择：

1. **状态编码**：比较 4 状态二进制编码、one-hot 编码、移位寄存器实现；选择面积更小且满足延迟上限的方案。
2. **输出寄存**：比较 `out_valid`/`match` 独立寄存 vs 与状态合并；选择面积更小的方案，但必须满足第 3 节输出保持要求。
3. **反压逻辑**：`in_ready` 的生成应尽量复用已有信号，避免冗余比较器。
4. **寄存器复用与无效翻转**：避免无意义翻转、减少宽多路选择器与冗余计数器；确保复位与空闲状态下没有多余的输出翻转。

**可检查判据**：
- `in_ready`、`out_valid`、`match` 由寄存器或明确组合逻辑驱动，不得悬空。
- 时序块使用 `if (enable) q <= d;` 形式；若使用 `case` 或 `else` 分支允许 `q <= q;` 但须注释说明其综合后等价于保持；**禁止**在空闲分支写 `q <= 0` 造成非预期清零（复位分支除外）。
- **禁止**：为降低面积而删减功能、改变时钟条件、跳过任何功能测试、违反延迟上限或改变握手协议。
- 上述为待实测验证的优化方向；是否真正节省面积/功耗须以综合网表与 VCD 实测确认，不得仅凭文本声称已优化。

## 7. 验收自检清单（生成代码前请逐项确认）

- [ ] 端口与 Spec 完全一致，单一 module，无例化、无 include、无 `$readmemh`。
- [ ] `in_ready`、`out_valid`、`match` 三个输出端口均被明确驱动。
- [ ] 输入 `1011011` 对应输出 `0001001`（重叠检测正确）。
- [ ] 每笔已接收输入恰好产生一笔输出，不丢失、不重复、不重排。
- [ ] 无反压时，输入于沿 `N` 接收，结果在 `N+1` 沿后以 `out_valid=1` 可见（延迟 ≤ 1 周期）；接收沿 `N` 之后、`N+1` 沿之前 `out_valid` 必须为 0（无组合直通）。
- [ ] 无反压时每周期可接收和输出一笔（满吞吐）。
- [ ] `out_valid=1 && out_ready=0` 时 `out_valid` 与 `match` 保持稳定。
- [ ] 反压期间 `in_ready=0`，不接收新 bit 覆盖未取走的输出。
- [ ] 同步低有效复位；时序块仅以 `posedge clk` 为敏感事件；复位清空检测历史与在途输出，`out_valid=0`；`rst_n` 在上升沿之间变化时输出不变。
- [ ] 复位释放后首拍 `in_ready=1`、`out_valid=0`。
- [ ] 函数内部不使用 `return`，用 Verilog-2005 风格给函数名赋值。
- [ ] 对任意输入通用，无测试向量硬编码。
- [ ] 第 6 节可测量约束（状态编码、输出寄存、反压逻辑、寄存器复用）已落实。
- [ ] `iverilog -g2012 -Wall` 编译无 signed/width 警告；Yosys 综合无 SYNTH FAILED。

## 8. 待确认项（Spec 存在歧义或缺失；以下保守值仅为可执行性选定，非 Spec 新增契约，不得声称已解决）

1. **复位期间 `in_ready` 的取值**：Spec 规定复位清空检测历史与在途输出并令 `out_valid=0`，但未明确复位采样沿期间 `in_ready` 是否必须为 0。**保守实现值：复位采样沿期间 `in_ready=0`，释放后第一拍 `in_ready=1`**。若固定 TB 在复位释放首拍即检查 `in_ready=1`，需按第 7 节自检项确认。
2. **复位期间 `match` 的取值**：Spec 未明确复位期间 `match` 是否必须为 0。**保守实现值：复位采样沿 `match=0`**（因 `out_valid=0`，`match` 不参与握手，固定 TB 不应在非 `out_valid` 周期采样 `match`）。
3. **`in_ready` 在 `out_valid=1 && out_ready=0` 时的精确行为**：Spec 要求“不得丢失、重复或重排输出”，但未明确反压期间是否必须 `in_ready=0`。**保守实现值：反压期间 `in_ready=0`**（单缓冲实现），保证不覆盖未取走的输出。若允许双缓冲（`in_ready=1` 同时保持输出），需 Spec 明确允许在途输出数量 > 1。
4. **延迟上限的精确边界**：“`N+1` 后以 `out_valid=1` 可见”中“后”是否含 `N+1` 沿本身。**保守实现值：结果在 `N+1` 沿之后（即 `N+2` 沿起）可见**，即从接收沿到 `out_valid` 可见沿最多 1 个周期。若固定 TB 要求 `N+1` 沿即 `out_valid=1`（组合直通），需 Spec 明确。**注：历史 TB 的 `one_cycle_latency_no_early_output` 检查要求接收沿后一拍内 `out_valid` 不得提前置 1，与本保守值一致；但 `match_latency_0` 检查在接收沿当拍即期望 `out_valid=0`，需确认 TB 采样点与“N+1 后可见”的精确对齐。**

## 9. 历史失败定向修复约束（本轮必须落实）

以下约束针对历史运行 `custom-20261211T060110457681` 的失败项，已并入上文，此处集中列出以便核对：

1. **`one_cycle_latency_no_early_output` / `match_latency_0`（`expected out_valid=0, got 1`）**：`out_valid` 必须由寄存器驱动，且仅在接收沿 `N` 之后的 `N+1` 沿才置 1；接收沿当拍及之后、`N+1` 沿之前 `out_valid` 必须为 0。禁止任何组合路径将 `out_valid` 提前置位。
2. **`overlap_output_2/3/5/6`、`match_output_2/3`（match 错位/out_valid 缺失）**：状态转移与输出对齐必须严格按“接收 bit 对应的 match 在下一拍输出”实现；重叠检测状态转移必须正确（`1011` 匹配后回到前缀 `1` 状态）。输出与输入逐 bit 对齐，不得错位一拍或多拍。
3. **`backpressure_hold`（`out_valid or match changed while out_ready=0`）**：`out_valid=1 && out_ready=0` 时，`out_valid` 与 `match` 必须由寄存器保持，不得被新输入或状态更新覆盖；反压期间 `in_ready=0`。
4. **`synchronous_reset_midcycle`（`output changed before reset clock edge`）**：复位必须为纯同步复位，时序块敏感列表仅 `posedge clk`，复位判断在块内 `if (!rst_n)`；`rst_n` 在上升沿之间变化不得影响任何寄存器输出。