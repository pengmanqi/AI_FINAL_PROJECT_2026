请直接实现一个可综合、可仿真的单模块 AES-128 加密核，并优先保证 FIPS-197 正确、教师 TB 通过和 Yosys 映射成功；在此基础上降低面积和动态功耗。只输出一个 ```systemverilog 代码块，其中包含完整的 `aes128` 模块；不要输出分析、解释、测试平台、多个候选实现或其他代码块。

## 固定接口
接口必须逐字保持如下端口名、方向和位宽，不得增加端口：

module aes128 (
    input  logic         clk,
    input  logic         rst_n,
    input  logic         start,
    input  logic [127:0] key,
    input  logic [127:0] plaintext,
    output logic         ready,
    output logic         done,
    output logic [127:0] ciphertext
);

所有逻辑（状态机、S-box、轮变换、密钥扩展）都必须写在这一个 module 内，不得例化子模块。

## 字节序与 AES 计算
严格实现标准 AES-128 加密，不实现解密。向量最高字节为 byte 0：输入的 `[127:120]` 是 byte 0，`[7:0]` 是 byte 15；输出采用相同顺序。AES 状态按 FIPS-197 列优先排列：第 (4c+r) 个字节对应 `state[r][c]`。例如输入 `00112233445566778899aabbccddeeff` 的首列为 `00,11,22,33`。轮密钥也按大端顺序处理，初始轮为 `state = plaintext XOR key`。

每个 AES 轮按如下顺序执行：
- 初始 AddRoundKey：`plaintext XOR key`。
- 第 1 至 9 轮：SubBytes、ShiftRows、MixColumns、AddRoundKey。
- 第 10 轮：SubBytes、ShiftRows、AddRoundKey，不执行 MixColumns。

ShiftRows 必须按 FIPS-197 将第 r 行循环左移 r 个字节。MixColumns 使用矩阵
`[[2,3,1,1],[1,2,3,1],[1,1,2,3],[3,1,1,2]]`，GF(2^8) 多项式为 `0x11b`；可用共享的 `xtime` 函数与 XOR 实现。密钥扩展按 AES-128 生成每轮 128-bit 轮密钥；每轮只保留当前轮密钥寄存器，不存储 11 组完整轮密钥。RotWord、SubWord、Rcon 和 10 轮次序必须正确。

## 面积与功耗优先的实现架构
采用紧凑的迭代架构，避免 10 轮完全展开：
1. 仅保留一个 128-bit 状态寄存器、一个 128-bit 当前轮密钥寄存器、少量轮计数/字节组计数和 FSM 状态；不建立 44-word 或 11-round-key 存储阵列。
2. 使用 **4 个组合 S-box 通道**。每个时钟周期处理状态的 4 个字节，4 个周期完成一轮的 16 字节 SubBytes。每轮前用一个密钥扩展周期产生下一轮密钥。总计算周期应明显小于 200（目标约 60 周期），禁止只用一个 S-box 逐字节串行处理。
3. 密钥扩展阶段与数据 SubBytes 阶段互斥，**复用同一组 4 个 S-box**：用组合输入选择器把四个 S-box 输入接到当前密钥字节或当前状态的四个字节；不要另外综合出一组密钥专用 S-box。每个输入通道只调用一次 S-box 函数。
4. 每轮数据的四组 S-box 结果写回状态的固定字节切片；四组完成后再做 ShiftRows、MixColumns（仅第 1 至 9 轮）和当前轮 AddRoundKey。第 10 轮完成时锁存 ciphertext 并产生 done。
5. 忙碌期间忽略 start；只在空闲且 start=1 的上升沿采样 key/plaintext。轮密钥和状态仅在需要时更新；空闲时让 S-box 输入保持常量或稳定值，减少无意义翻转。不要加入无用寄存器、宽存储阵列、流水线、预计算全部轮密钥或不必要的宽多路选择器。

实现前请在内部核对该架构的轮次与字节计数：每轮必须处理全部 16 个状态字节，轮密钥必须与对应轮号匹配；第 10 轮不得 MixColumns。不要为减少逻辑而牺牲可验证的功能正确性。

## 握手、复位、延迟
- `rst_n` 是同步低有效复位，只能在 `posedge clk` 生效；禁止异步复位写法。复位采样时清除忙碌状态和 done；复位释放后模块空闲、`ready=1`、`done=0)。忙碌中复位必须放弃当前运算并回到空闲。
- 空闲时 `ready=1`。在 `posedge clk` 采样到 `start && ready` 时锁存输入并开始加密；忙碌时忽略 start。
- 完成时令 `done=1` 恰好一个周期，且该周期 `ciphertext` 正确、`ready=0)。下一周期 `done=0`、`ready=1)，允许继续接受下一次加密。不得在非完成周期依赖 ciphertext 的值。
- 从接受 start 的时钟沿之后起算，必须在 200 个时钟周期内拉高 done；不得等待外部 ready/反压信号，因为本接口没有该信号。

## S-box 与实现正确性
AES-128 S-box（行=高 4 位，列=低 4 位；必须逐项照录）：
```text
     0 1 2 3 4 5 6 7 8 9 a b c d e f
0x00 63 7c 77 7b f2 6b 6f c5 30 01 67 2b fe d7 ab 76
0x10 ca 82 c9 7d fa 59 47 f0 ad d4 a2 af 9c a4 72 c0
0x20 b7 fd 93 26 36 3f f7 cc 34 a5 e5 f1 71 d8 31 15
0x30 04 c7 23 c3 18 96 05 9a 07 12 80 e2 eb 27 b2 75
0x40 09 83 2c 1a 1b 6e 5a a0 52 3b d6 b3 29 e3 2f 84
0x50 53 d1 00 ed 20 fc b1 5b 6a cb be 39 4a 4c 58 cf
0x60 d0 ef aa fb 43 4d 33 85 45 f9 02 7f 50 3c 9f a8
0x70 51 a3 40 8f 92 9d 38 f5 bc b6 da 21 10 ff f3 d2
0x80 cd 0c 13 ec 5f 97 44 17 c4 a7 7e 3d 64 5d 19 73
0x90 60 81 4f dc 22 2a 90 88 46 ee b8 14 de 5e 0b db
0xa0 e0 32 3a 0a 49 06 24 5c c2 d3 ac 62 91 95 e4 79
0xb0 e7 c8 37 6d 8d d5 4e a9 6c 56 f4 ea 65 7a ae 08
0xc0 ba 78 25 2e 1c a6 b4 c6 e8 dd 74 1f 4b bd 8b 8a
0xd0 70 3e b5 66 48 03 f6 0e 61 35 57 b9 86 c1 1d 9e
0xe0 e1 f8 98 11 69 d9 8e 94 9b 1e 87 e9 ce 55 28 df
0xf0 8c a1 89 0d bf e6 42 68 41 99 2d 0f b0 54 bb 16
```

S-box 必须是完整且逐项正确的标准 AES S-box。为兼容课程旧版 Yosys，优先用模块内 Verilog-2005 风格的组合函数和完整 `case` 查表实现：函数声明使用 `function [7:0] ...; input [7:0] ...; begin ... end endfunction`，函数结果通过给函数名赋值；列出 256 个输入值，每个输入都必须有对应输出，并有安全的 default。不要手写 GF 求逆或使用不确定的简化公式。

以下公开向量必须得到精确结果：
- key `000102030405060708090a0b0c0d0e0f`，plaintext `00112233445566778899aabbccddeeff`，ciphertext `69c4e0d86a7b0430d8cdb78070b4c55a`。
- key 与 plaintext 全零，ciphertext `66e94bd4ef8a2c3b884cfa59ca342b2e`。
- key `2b7e151628aed2a6abf7158809cf4f3c`，plaintext `3243f6a8885a308d313198a2e0370734`，ciphertext `3925841d02dc09fbdc118597196a0b32`。

实现必须对任意 key/plaintext 通用，不能针对这些向量硬编码。教师 TB 还会检查重复加密、连续加密、忙时复位、done 单周期和延迟上限。

## 旧版工具兼容性（必须遵守）
教师仿真使用 `iverilog -g2012`；PPA 综合使用课程标准单元库和旧版 Yosys（运行环境可能为 Yosys 0.9），综合命令通过 `read_verilog -sv` 读取单个 RTL 文件。功能仿真通过并不代表 Yosys 能解析，必须优先使用保守的 Verilog-2005 可综合子集：
- 可以使用 `logic`、固定宽度向量、同步 `always @(posedge clk)`、固定 `case`、模块内静态函数和 `localparam`。
- 参数/常量声明不要写 `int` 类型；需要整数常量时写 `localparam integer NAME = ...`。避免 `localparam int`、`parameter int`，它们会让旧版 Yosys 在解析阶段报语法错误。
- 不使用函数 `return`、动态数组/动态索引、数组端口、结构体、枚举类型、class、interface、assertion、DPI、时钟门控、`include`、`$readmemh`、外部文件或 IP。
- 不使用依赖仿真器扩展的语法、未定宽常量或有符号隐式转换。常量和中间量显式定宽；组合函数完整赋值，避免 latch；时序寄存器只用非阻塞赋值。
- 不定义测试平台，也不修改模块接口。最终 RTL 必须能由 Icarus 编译，并能被 Yosys 完成标准单元映射。

现在直接输出完整的 `aes128` RTL。