"""RTL Planner 子 Agent：规划模块与文件结构。"""

from __future__ import annotations

import json
from pathlib import Path

from ai_eda.agent.skills.fifo_area_power import evaluate as evaluate_fifo_skill
from ai_eda.agent.skills.rv32i5_contract import is_advanced_rv32i5_tier

from .base import SubAgent
from .common import PLANNER_SYSTEM_PROMPT, extract_json_payload, validate_plan
from .l1_memory import render_l1_memory


class PlannerAgent(SubAgent):
    name = "planner"
    title = "02 · RTL Planner"
    node_type = "planner"

    def run(self, parser_handoff: Path) -> Path:
        incoming = self.runtime.read_handoff(parser_handoff)["payload"]
        artifacts = incoming.get("artifacts") or {}
        spec_ref = artifacts.get("spec")
        if not isinstance(spec_ref, str):
            raise ValueError("Parser → Planner handoff 缺少 spec artifact")
        effective_spec = self.runtime.read_text_artifact(spec_ref)
        skill_result: dict | None = None
        skill_ref: str | None = None
        skill_prompt = ""
        project_id = (self.runtime.options.get("project") or {}).get("id")
        if self.runtime.options.get("planner_skill") and project_id == "stream_filter":
            skill_result = evaluate_fifo_skill(effective_spec)
            skill_ref = self.runtime.write_json_artifact("planner_skill.json", skill_result)
            skill_prompt = (
                "\n\nPlanner Skill 已运行，下面是面积/功耗预评估与架构参数。"
                "必须把 architecture 字段原样写入计划，并要求所有 Coder 严格遵守其中的 coder_directives：\n"
                f"{json.dumps(skill_result, ensure_ascii=False, indent=2)}\n"
            )
        project_id = (self.runtime.options.get("project") or {}).get("id")
        l0_constraints = ""
        l1_constraints = ""
        if project_id == "rv32i5":
            l0_constraints = (
                "这是 RV32I L0 基础五级流水线项目。modules 必须严格按 Spec 的八个必需模块/文件规划："
                "rv32i5、if_stage、id_stage、ex_stage、mem_stage、wb_stage、hazard_unit、forwarding_unit；"
                "不得规划 icache/dcache、branch_predictor、ready/valid 存储器握手或任何 L1+ 功能。"
                "为每个模块冻结完整端口名、方向、位宽及 valid/stall/flush 语义；外部顶层端口必须与 Spec 完全一致。每个模块的端口标识符必须全局唯一，禁止同一名称同时出现在 input 与 output；尤其 mem_stage 中用于前递的上一拍 WB 输入必须命名为 wb_rd/wb_reg_write/wb_data，而本级 MEM/WB 寄存器输出命名为 memwb_rd/memwb_reg_write/memwb_wb_data；ex_stage 的上一拍 EX/MEM 前递值命名为 fwd_exmem_alu_result，本级输出命名为 exmem_alu_result。任何旧流水级输入与本级输出重名都必须为输入加 fwd_ 前缀。"
                "规划 id_stage 增加专用 x10_value 输出（直接读寄存器堆 x10，不受 dbg_reg_addr 控制），并将其连接到 wb_stage，确保 ECALL 提交的 exit_code 独立于调试端口选择。 if_stage 必须有 halted 输入，并在 halted=1 时冻结 PC 和 IF/ID（即使 halt_pending 已清零）；顶层必须把 WB 的 halted 回连到 IF。特别写明 ECALL 的逐拍契约：检测拍由 IF/ID 正常送入 ID/EX，同时设置 halt_pending；"
                "后续每拍继续推进到 EX/MEM、MEM/WB，再仅由 WB 提交 halted/exit_code。"
                "halt_pending 只阻止更年轻指令进入/前进，不得冻结 ID/EX，不得 kill 已接收的 ECALL；"
                "idex_kill 只用于 load-use bubble 或更老分支 redirect。"
                "给出组合依赖图：imem_addr/PC、redirect、hazard stall、ifid_kill、idex_kill 必须由寄存器状态与当前输入形成无环组合逻辑；"
                "组合逻辑强制仅用连续 assign 或完整 always @*；禁止在任何 L0 文件中使用 always_comb（固定 Icarus 工具链中相互触发的 always_comb 会导致 delta-cycle 不前进和教师 TB 超时）。所有组合块先给默认值，禁止读写同一输出形成自反馈或跨块组合环；规划时标明 PC/redirect/hazard/dmem_addr/dmem_valid 依赖方向。dmem_valid 必须为连续 assign 且由 rst_n 与 halted 屏蔽，在第一个时钟沿前解析为 0。"
                "load 数据端口返回按 dmem_addr[31:2] 对齐的小端 32 位字；必须注明先按 8*dmem_addr[1:0] 右移再执行 LB/LBU/LH/LHU 选择与扩展。明确 I/S/B/U/J 立即数字段与 JAL/JALR redirect/link 路径。固定课程工具链使用 Yosys 0.9，常量优先用 localparam [N:0]，避免 localparam logic 类型声明；for 循环变量在模块级声明 integer，避免 for (int i=...)。"
                "若 Tester 只给出 simulation_timeout 且没有 trace，修复计划必须区分 ECALL 停滞与零时间组合振荡两类假设，不能虚构观测值。\n\n"
            )
        if is_advanced_rv32i5_tier(project_id):
            l1_constraints = (
                "这是 L1/L2/L3 高级 RV32I 项目。内部模块端口必须全局唯一，任何模块不得将同一标识符同时定义为 input 和 output。特别是 mem_stage：上一拍 WB 前递输入必须命名 wb_rd、wb_reg_write、wb_data；本拍 MEM/WB 级输出必须命名 memwb_rd、memwb_reg_write、memwb_wb_data。禁止输入与输出两侧都使用 memwb_rd/memwb_reg_write；rv32i5 顶层只对每个子模块命名端口连接一次，并按真实方向将 wb_stage 的 wb_* 输出连到 mem_stage 的 wb_* 输入。\n"
            )
        memory_constraints = (
            render_l1_memory(
                "first fetch if_req_pending redirect flush_epoch hold increment once icache hit response acceptance edge following cycle ALU funct3 funct7 immediate LUI AUIPC byte lane load store forwarding exit_code halted ECALL",
                limit=6,
            )
            if is_advanced_rv32i5_tier(project_id) else ""
        )
        prompt = (
            l0_constraints
            + l1_constraints
            + ("\n\nRun-local design guardrails distilled from prior L1 failures (abstract rules only; do not copy RTL):\n" + memory_constraints if memory_constraints else "")
            + "根据下面的 Spec 规划 RTL 项目的模块与文件结构。每个模块必须能由一个文件独立实现；"
            "所有模块最终会一起用教师 TB 编译验收。每个 module 的 interfaces 必须写全端口名、方向、位宽；"
            "跨模块信号在两端必须使用同名、同方向、同宽度，不能只写一句总结。\n"
            + skill_prompt
            + f"\nSpec：\n{effective_spec}\n\n"
            "请只返回约定的 JSON 对象。"
        )
        event = self.runtime.begin_event("planner", self.node_type, self.title, prompt)
        planner_options = ({"temperature": 0.0, "thinking": False}
                           if is_advanced_rv32i5_tier(project_id) else None)
        result = self.runtime.call_model(event, prompt, PLANNER_SYSTEM_PROMPT,
                                         model_options=planner_options, json_mode=True)
        plan = validate_plan(
            extract_json_payload(result.get("answer") or ""), project_id=str(project_id or "")
        )
        if skill_result is not None:
            plan["architecture"] = skill_result
        plan_ref = self.runtime.write_json_artifact("plan.json", plan)
        self.save_context(
            spec_ref=spec_ref,
            plan_ref=plan_ref,
            planner_skill_ref=skill_ref,
        )
        self.finish(
            event,
            "info",
            response=json.dumps(plan, ensure_ascii=False, indent=2),
            reasoning=event.get("reasoning"),
            usage=event.get("usage"),
        )
        return self.runtime.write_handoff(
            "planner",
            "coder",
            {
                "artifacts": {
                    "spec": spec_ref,
                    "plan": plan_ref,
                    **({"skill": skill_ref} if skill_ref else {}),
                }
            },
            label="Planner → Coder: Spec / Plan artifacts",
        )
