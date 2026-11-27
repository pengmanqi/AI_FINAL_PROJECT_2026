"""Parser / Planner / Coder / Tester / Diagnoser / Patch Agent 共用的协议与工具函数。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from ai_eda.agent.reporting import report_summary, stage_label
from ai_eda.agent.skills.rv32i5_contract import is_advanced_rv32i5_tier

PARSER_SYSTEM_PROMPT = """You are the Spec Parser of a digital IC design agent.
Decide whether the given design spec (plus user supplements and previous parser addendum) is sufficient to implement, plan, and verify the design.
Your job is to SUPPLEMENT and CORRECT the original spec, never to summarize or replace it.

Blocking gaps (ask the user):
- missing/contradictory top-level ports, clock/reset, ISA behavior, external bus handshake, ECALL/halt behavior, file/task structure, or externally observable test expectations;
- requirements that make a correct implementation impossible or make PASS depend on an undefined architectural choice.

Non-blocking details (do NOT ask; record short assumptions in spec_addendum instead):
- internal module port names, internal handshake/FSM/state encoding details;
- Cache refill arbitration, epoch bit-width/implementation, internal buffers/queues, predictor table encoding;
- ROB/rename/issue implementation details not externally observable;
- optional auxiliary file names or internal RAM implementation choices.
These belong to Planner/Coder/Diagnoser/Patch Agent and may be frozen later; do not block the flow on them.

When only non-blocking gaps remain, set sufficient=true, missing=[], questions=[], and put concise assumptions in spec_addendum.
Keep every original requirement intact. Return ONLY a JSON object:
{"sufficient": true|false, "missing": ["..."], "questions": ["..."], "spec_addendum": "only additional/corrected requirements or assumptions in Markdown; empty if none"}
Do not put the full original spec in spec_addendum. Do not return Markdown fences or extra text."""

PLANNER_SYSTEM_PROMPT = """You are the RTL Planner of a digital IC design agent.
Given the frozen spec, plan the project module and file structure. The agent will write each file separately.
Return ONLY a JSON object:
{"project_name": "...", "top_module": "...", "modules": [{"name": "module_name", "file": "rtl/module_name.sv", "description": "short responsibility", "interfaces": "complete port contract: every port name, direction and width; for each inter-module signal use the same name/width in all modules"}], "notes": "..."}
Use only relative paths ending in .sv. Every module must be implementable in one file. The interfaces field is the interface contract: list every port name, direction and width, and use identical names/widths for a signal in every module. Do not return Markdown fences or extra text."""

RV32I_L1_CODE_PATTERNS = """RV32I L1 tactical patterns (use these structures; keep interfaces from the plan):
Interface naming is a hard contract: in mem_stage, the previous WB forwarding inputs are wb_rd, wb_reg_write, wb_data; current MEM/WB registered outputs are memwb_rd, memwb_reg_write, memwb_wb_data. Never declare any port identifier twice or use one identifier for both an input and output. The top-level must connect each named port exactly once to the matching producer.
1) IF response / stall (cpu_resp_valid has no ready/backpressure input):
  A one-cycle response MUST be consumed exactly once, but MUST NOT overwrite a valid IF/ID instruction while downstream stall is active. Use a one-entry response skid buffer carrying {saved_request_pc, pc_plus4, instruction, valid}. On cpu_resp_valid && stall, keep IF/ID valid/PC/instruction unchanged and save the pulse and its request PC in the skid buffer. Advance fetch PC only consistently with the saved response. Do not launch another CPU-side I-cache request while the buffer is occupied unless the same cycle drains the older item and retains the new response. When stall clears, transfer the oldest buffered response into IF/ID exactly once; support simultaneous drain/refill or throttle requests to avoid overflow. Redirect/flush may discard only wrong-epoch responses, never older valid pipeline instructions. Never pair a response with the live PC. ID samples IF/ID at every rising edge, so valid denotes a one-edge transfer: after ID consumes it, clear valid unless replacing it with a new response; hold the tuple only while an explicit stall blocks ID, and gate ID/EX capture with the actual flush. Never leave consumed IF/ID valid asserted across a cache-miss gap.
  Priority: reset > older EX redirect/flush > halt stop for new fetches > stall with response buffering > normal response consume/request launch. A response coincident with stall may never replace IF/ID. Never clear IF/ID valid or metadata on stall.
2) MEM response:
  if (mem_active) begin
    if (cpu_resp_valid) begin mem2wb_valid<=1; ...; mem_active<=0; mem_wait_resp<=0; end
    else if (!mem_wait_resp && cpu_req_ready) mem_wait_resp<=1;
  end
3) DCache word/store (Icarus 11 + Yosys 0.9 compatibility):
  - If line_valid/tag/data are unpacked arrays, do not combine a dynamic array index with a part-select (e.g. line_data[idx][wsel*32 +: 32]); Icarus reports that the array index must be constant.
  - In combinational logic, select the line with an explicit case(idx) whose branches use constant array indices (0..15), assigning selected_valid, selected_tag, and selected_line in every branch/default. Then select a word with case(wsel) and fixed slices selected_line[31:0], [63:32], [95:64], [127:96]. Merge byte lanes using fixed cases/slices too; avoid variable loop indices into unpacked arrays or variable part-select bases.
  - If writing unpacked arrays, use explicit constant-index case branches for the selected line. Do not try to fix an array-index error by replacing idx with a loop variable; the loop variable is not a constant index to Icarus.
  - L1 hazard_unit must have explicit clk and rst_n inputs because flush_epoch is a registered 2-bit counter; reset it synchronously to 0 and increment on redirect or halt-pending entry. Keep only combinational hazard outputs in always @*. No hidden clock or empty always_ff blocks.
  - D-Cache store hit: merge only enabled bytes into the selected cached word and issue exactly one write-through transaction. D-Cache store miss MUST be write-allocate: refill all four words, merge the store byte lanes into the requested word, install the complete updated line as valid, and issue exactly one write-through transaction. Never use a no-write-allocate/invalidate fallback; it contradicts the L1 Spec.
4) ICache refill and wrong-path cancellation:
  // The fixed course memory can assert mem_resp_valid in the SAME cycle that
  // mem_req_valid && mem_req_ready accepts a refill word. On that acceptance
  // edge, consume mem_resp_valid immediately even when the old refill_req_pending
  // register is 0; otherwise the one-cycle response is lost and fetch deadlocks.
  // If no response accompanies acceptance, set pending and wait for the later pulse.
  // Before every accepted beat, mem_req_addr MUST already equal line_base + 4*refill_word.
  // Updating the address on the same edge that mem_req_ready accepts a request is too late:
  // the memory samples the old address on that edge. Advance the next address when the
  // preceding response is consumed, or derive it combinationally from the stable word index.
  // Keep an already asserted mem_req_valid/address stable until mem_req_ready accepts it.
  // If its saved epoch no longer matches the current epoch, finish only the accepted
  // external beat, do not launch later refill words, and discard the response.
  // An epoch-mismatched refill must NOT update cache data, tag, or valid bits.
  // For a current-epoch refill, build the completed line using the current final
  // mem_resp_data for word3 before installing it and returning the saved requested word.
5) EX forwarding:
  rs1_fwd = id2ex_rs1_val;
  if (fwd_a==2'b10) rs1_fwd = ex2mem_result;       // EX/MEM ALU result
  else if (fwd_a==2'b01) rs1_fwd = mem2wb_wdata;   // MEM/WB result
  // same for rs2; ex2mem_result for JAL/JALR must be pc4, not the address ALU output.
6) Halt: only WB sees mem2wb_valid && mem2wb_is_ecall and sets halted/exit_code; preserve is_ecall through stall.
"""

RV32I_PIPELINE_CHECKLIST = """RV32I L1/L2 implementation hard checks (the frozen Spec is authoritative; patterns below are guidance only and must never override it):
- Icarus 11 syntax rule: never apply a part-select directly to a concatenation expression. First assign the complete concatenation to a declared packed temporary, then select fixed slices from that signal. For I-Cache refill completion, form the 128-bit line with the current final response in bits [127:96] and the prior three words in [95:0], then use an explicit case with slices [31:0], [63:32], [95:64], [127:96].
- ANSI port declaration audit: every identifier appears only once in a module port list. Never declare the same MEM/WB signal as both input and output, and never redeclare a port in the module body. Before returning each complete file, compare its module header against the Plan and scan for duplicate declarations.
- For the fixed Icarus event simulator, write combinational logic with continuous assignments or complete always @* blocks; do not use always_comb in L1/L2 RTL. Give every output a default on every path and never self-read a signal assigned in the same combinational process. Avoid zero-delay combinational feedback across modules.
- hazard_unit is a pure control block: reference only signals listed in its Plan interface, do not infer EX targets/PC signals unless they are explicit ports, and do not add hidden clocked state.
- One-cycle response pulses: if a cache/bus producer asserts resp_valid for one cycle, the consumer must capture resp_valid unconditionally before checking a wait/ready flag; never rely on a wait flag that is set only on the following cycle. This does NOT permit overwriting a blocked consumer: if IF/ID is stalled and the response has no ready signal, retain it in a skid buffer while holding the existing IF/ID tuple stable.
- IF response conservation: for every accepted I-cache CPU request, preserve its {PC,instruction} response until exactly one IF/ID transfer or an explicit wrong-path epoch discard. During stall, IF/ID valid/PC/instruction and ID/EX metadata remain stable; an incoming pulse must be buffered, and no newer request may overrun the buffer.
- Fetch startup and progress: after reset deassertion, initiate the first I-cache request without requiring a branch redirect; do not reset a pending-request bit to 0 and then wait forever for a response that can never be requested. Advance the aligned fetch PC only when the corresponding response is captured, hold request address/valid through the handshake, and keep the response associated with its saved request PC.
- Branch redirect interface: the resolved actual next PC must travel explicitly from EX/branch resolution through hazard/control to IF; the planner must list its exact port and width on every module boundary and top-level instance. Never reference an undeclared target such as actual_next_pc inside hazard_unit, and never substitute a guessed internal name for a missing port.
- Stall/freeze: while load_use_stall, mem_stall, or structural stall is active, hold IF/ID valid and ID/EX valid; never clear a valid instruction just because the downstream stage is stalled.
- ECALL/halt: ECALL must stay valid through ID -> EX -> MEM -> WB while stalls are active; only WB may set halted/exit_code. Do not drop an ECALL that is waiting in IF/ID while ID is frozen.
- Cache word lanes: for a 128-bit line, word selection is wsel*32 bits, not wsel*4 bit. With unpacked cache arrays, first select a whole line through explicit constant-index case branches, then use case(wsel) with fixed 32-bit slices; avoid line_data[idx][wsel*32 +: 32], line_data[i][...], and variable-index loops in Icarus 11.
- Store merge: write-through store hit must merge only byte-enable lanes into the line. A store miss is write-allocate: refill all four words, merge the enabled lanes into the requested word, install the complete updated line as valid, and issue exactly one write-through transaction. Never invalidate the line as a no-write-allocate fallback.
- Cache handshake timing: on the accepted-request edge (mem_req_valid && mem_req_ready), process a simultaneous mem_resp_valid pulse immediately even if the prior-cycle pending bit is 0. The course memory may return data in that same cycle; a pending-bit-only if(pending) if(resp_valid) structure loses it. If the response is not simultaneous, then set pending and wait. Apply the same rule to I-cache and D-cache read/write-through transactions when the interface permits same-cycle response.
- Cache line refill: hold each already asserted external request's valid/address stable until ready accepts it. On redirect/halt epoch mismatch, do not issue any unaccepted remaining refill words; discard the wrong-path refill and do not update cache data, tag, or valid. For the current epoch, install a line only after all four words arrive.
- I-Cache refill word3: use the current last memory response for word3, not an old/empty refill register.
- I-Cache miss response must return the requested instruction word, not the whole line/truncated low word: on refill completion form completed_line={mem_resp_data, refill_data[95:0]} and select by saved request word offset with fixed slices [31:0], [63:32], [95:64], [127:96]. Save the request offset at miss time; do not use a live CPU address that may have changed. Install the same completed_line into the selected cache entry.
- Top-level integration: every hazard/flush output must reach its consumer. Route the resolved EX branch/JAL/JALR target to IF; never feed a tied-zero placeholder. Gate ID/EX valid on load-use/redirect flush without a combinational loop in hazard detection. EX/MEM and MEM/WB forwarding data must be distinct age-ordered paths. WB exit_code must sample architectural x10 independently from dbg_reg_addr/dbg_reg_data. Once halted, stop launching younger fetches and keep the externally observed fetch address stable.
- Forwarding: implement BOTH EX/MEM (fwd=2'b10) and MEM/WB (fwd=2'b01) paths; JAL/JALR EX/MEM result must select pc4/pc according to wb_sel, never blindly forward ALU result.
- Halt/reset: synchronous active-low reset, dmem_valid=0 during reset; halted/exit_code are registered and stable after ECALL commits.
"""

RV32I_L0_PIPELINE_CONTRACT = """RV32I L0 only (project id rv32i5): obey these constraints; do not apply any cache/predictor/ready-valid-bus design.
- Generate exactly the eight required modules/files in the Spec: rv32i5, if_stage, id_stage, ex_stage, mem_stage, wb_stage, hazard_unit, forwarding_unit. Do not add cache, predictor, feature, or handshake ports.
- L0 imem/dmem are combinational zero-wait Harvard interfaces. imem_rdata is the instruction at imem_addr in the same cycle. dmem_valid is a one-cycle MEM-stage pulse; loads sample dmem_rdata at the MEM/WB edge. There are no imem_ready, dmem_ready, resp_valid, cache refill, or cache line signals.
- Preserve valid bits in every pipeline register. A bubble/flush clears valid, not arbitrary datapath values. Gate all writes, memory operations, branches, hazards, ECALL, and forwarding by valid.
- EX forwarding priority: youngest matching EX/MEM ALU-or-link result, then MEM/WB final writeback data. Do not forward a load from EX/MEM before its data exists. x0 never forwards or stalls. Include same-cycle WB-to-ID bypass.
- A load-use dependency stalls PC and IF/ID for one cycle and clears ID/EX valid. A taken branch/JAL/JALR in EX has priority over a simultaneous load-use stall and clears IF/ID and ID/EX valid. No delay slot.
- ECALL must advance exactly like a normal valid instruction through ID/EX → EX/MEM → MEM/WB. At the rising edge where ifid_valid && ECALL is consumed, ID/EX captures a valid ECALL while halt_pending is set. In following cycles ID/EX must accept the next IF/ID valid (or bubble); NEVER hold ID/EX merely because halt_pending=1. Such a hold traps ECALL in ID/EX forever and causes the teacher TB simulation_timeout.
- halt_pending is only an instruction-fetch/younger-instruction stop request: stop advancing/fetching younger instructions and clear their IF/ID valid, but allow every older instruction and the ECALL already accepted into ID/EX to drain. Keep redirect/flush priority for an older taken control transfer. Do not assert idex_kill for ECALL or halt_pending; idex_kill is only for a real load-use bubble or redirect flush.
- L0 timeout triage: track the same ECALL valid bit and ecall bit at IF/ID, ID/EX, EX/MEM, MEM/WB, then WB commit. Find the first stage where it fails to advance. If Tester supplies no trace, label the root-cause hypothesis tentative; also inspect zero-delay combinational feedback, self-dependent always_comb assignments, incomplete combinational assignments/latches, and request/redirect loops that can prevent simulation time from advancing. Do not claim an internal trace value that Tester did not report, do not fix timeout by directly asserting halted in ID, and do not mask/remove the timeout check.
- Combinational structure (mandatory for this L0 toolchain): implement combinational logic only with continuous assign statements or complete always @* blocks. Do NOT use always_comb anywhere in generated L0 RTL; Icarus can repeatedly schedule interacting always_comb blocks without advancing simulation time, to avoid event-driven zero-time re-scheduling in the selected Icarus/Yosys toolchain. Every always @* must assign every output/temp on every path, use defaults before branches/case, and must not read a signal that the same block writes as its previous value. Draw/check the dependency graph so no combinational cycle reaches PC, imem_addr, decode/redirect, hazard or memory address/valid. Keep all state changes in posedge always_ff blocks.
- Set halted/exit_code only when a valid ECALL commits in WB; exit_code is the committed x10. Do not let ECALL write registers or access dmem. The register file must expose the current architectural x10 through a dedicated internal id_stage output (for example x10_value), wired directly to wb_stage; do not derive it from dbg_reg_addr/dbg_reg_data, because the teacher TB may change the debug address and exit_code must be correct independent of debug reads.
- Synchronous active-low reset only. Reset PC/registers/pipeline valids/halted/exit_code at posedge; dmem_valid must resolve to known 0 combinationally from rst_n=0 before the first reset edge. Put this reset mask on the actual dmem_valid output (a continuous assign is suitable), not only inside clocked reset logic. Once halted, freeze PC/registers and suppress dmem_valid. The IF stage must receive halted as an explicit input and hold PC whenever halted=1 (even if hazard_unit clears halt_pending); relying only on halt_pending allows imem_addr to resume changing after WB asserts halted.
- The fixed course synthesis uses Yosys 0.9. For constant encodings use Yosys-0.9-compatible declarations such as localparam [3:0] ALU_ADD = 4'd0; avoid typed localparam logic declarations (for example localparam logic [3:0]), which this frontend rejects. For reset loops, declare integer i at module scope and use classic for (i = 1; i < 32; i = i + 1); do not declare int inside the for header, which Yosys 0.9 rejects. Keep the required synthesizable SystemVerilog interfaces and avoid unsupported constructs.
- Store lane rules: SW be=1111; SH replicates the low halfword and selects 0011/1100 by addr[1]; SB replicates the low byte and shifts one-hot be by addr[1:0]. dmem_rdata is the aligned 32-bit little-endian word at {dmem_addr[31:2],2'b00}; before LB/LBU/LH/LHU selection, compute shifted_word = dmem_rdata >> (8*dmem_addr[1:0]), then select/sign-extend shifted_word[7:0] or shifted_word[15:0]. LH/LHU are valid only at offset 0 or 2. Do not load byte zero for every address. Test offsets 0,1,2,3 and negative signed byte/halfword values.
- Immediate/control decode audit: I/S/B/U/J immediate bit positions and sign extension must match RV32I exactly; S immediate is {instr[31:25],instr[11:7]}, B/J include the low zero bit. For shifts, use shamt=instr[24:20] and check funct7. Assign each control field once per decode path. In particular JAL/JALR must retain the jump selector; never overwrite c_jump with JUMP_NONE later in the same case arm. Assert redirect targets and link writeback separately. Run directed tests for negative immediates, JAL, JALR, all six branch conditions, and load-use/store-forwarding.
- Result-path contract across EX/MEM/WB: LUI writes the zero-extended U immediate; AUIPC writes the instruction PC plus U immediate; JAL/JALR write PC+4 while redirect target is computed independently; loads write the selected/sign- or zero-extended memory value; other ALU instructions write the ALU result. Carry JAL/JALR link through the normal non-load result path; a one-bit load-select may select load versus non-load data only.
- Forwarding age contract: EX/MEM forwarding uses that stage's final non-load result (including PC+4 for jumps) and has priority over MEM/WB; never forward EX/MEM load data before it exists. MEM/WB forwarding must use the registered final WB value for the older instruction, identical to the value sent to the register-file write port; do not drive a signal named MEM/WB from current EX/MEM combinational logic.
- Hazard source qualification: compare a load destination only against source operands actually used by the decoded IF/ID instruction. Do not interpret immediate bits as rs2 and insert false stalls. A true load-use dependency holds PC and IF/ID for one cycle and inserts exactly one ID/EX bubble.
- Generate true five-stage IF/ID/EX/MEM/WB behavior; straight-line ALU CPI=1, one load-use bubble, at most two control bubbles. Do not serialize instructions in a multi-cycle controller.
- Do not import L1 code patterns. Do not invent bus handshakes absent from the L0 interface.
"""

MAX_PARSER_ROUNDS = 3
MAX_TEST_ATTEMPTS = 4
SV_PATH_PATTERN = re.compile(r"^[A-Za-z0-9_./-]+\.sv$")
MODULE_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def extract_json_payload(text: str) -> dict[str, Any]:
    """从模型回答中提取第一个 JSON 对象（兼容 ```json 围栏）。"""
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        payload = json.loads(raw)
        if isinstance(payload, dict):
            return payload
    except json.JSONDecodeError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        candidate = raw[start : end + 1]
        try:
            payload = json.loads(candidate)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            pass

        # Decode the first complete object even if the provider appends a
        # malformed trailing top-level field after it. The caller only consumes
        # the structured object; explanatory tail text is non-authoritative.
        try:
            payload, _ = json.JSONDecoder().raw_decode(candidate)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            pass

    raise ValueError("模型没有返回合法的 JSON 对象")


def safe_project_path(run_dir: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative.strip():
        raise ValueError("RTL 文件路径不能为空")
    relative = relative.strip().replace("\\", "/")
    if not SV_PATH_PATTERN.fullmatch(relative):
        raise ValueError(f"RTL 文件路径必须是相对 .sv 路径：{relative}")
    project_root = (run_dir / "project").resolve()
    candidate = (project_root / relative).resolve()
    if project_root not in candidate.parents:
        raise ValueError(f"RTL 文件路径越出项目目录：{relative}")
    return candidate


def validate_plan(payload: dict[str, Any], *, project_id: str | None = None) -> dict[str, Any]:
    modules = payload.get("modules")
    if not isinstance(modules, list) or not modules:
        raise ValueError("Planner 没有返回 modules 列表")
    clean_modules: list[dict[str, str]] = []
    seen_names: set[str] = set()
    seen_files: set[str] = set()
    normalized_interfaces = False
    for item in modules:
        if not isinstance(item, dict):
            raise ValueError("Planner 的 module 条目格式无效")
        name = item.get("name")
        file = item.get("file")
        if not isinstance(name, str) or not MODULE_NAME_PATTERN.fullmatch(name):
            raise ValueError("Planner 返回了非法模块名")
        if name in seen_names:
            raise ValueError(f"Planner 重复声明模块：{name}")
        if not isinstance(file, str):
            raise ValueError("Planner 的模块缺少 file")
        file = file.strip().replace("\\", "/")
        if not SV_PATH_PATTERN.fullmatch(file):
            raise ValueError(f"Planner 返回了非法文件路径：{file}")
        if file in seen_files:
            raise ValueError(f"Planner 重复声明文件：{file}")
        seen_names.add(name)
        seen_files.add(file)
        interfaces = str(item.get("interfaces") or "")[:5000]
        if is_advanced_rv32i5_tier(project_id) and name == "hazard_unit":
            if not re.search(r"\binput\s+(?:(?:logic|wire|reg)\s+)?clk\b", interfaces):
                interfaces = "input logic clk; " + interfaces
            if not re.search(r"\binput\s+(?:(?:logic|wire|reg)\s+)?rst_n\b", interfaces):
                interfaces = "input logic rst_n; " + interfaces
            normalized_interfaces = True
        if (project_id == "rv32i5" or is_advanced_rv32i5_tier(project_id)) and interfaces:
            # Keep ANSI port identifiers unique. Advanced MEM-stage WB-forward
            # inputs have stable wb_* names; current MEM/WB outputs retain memwb_*.
            port_pattern = re.compile(
                r"\b(input|output|inout)\s+(?:(?:logic|wire|reg)\s+)?(?:\[[^\]\r\n]+\]\s*)?([A-Za-z_][A-Za-z0-9_]*)"
            )
            matches = list(port_pattern.finditer(interfaces))
            by_name: dict[str, list[Any]] = {}
            for match in matches:
                by_name.setdefault(match.group(2), []).append(match)
            spans: list[tuple[int, int, str]] = []
            renamed: set[tuple[int, int]] = set()
            used = {match.group(2) for match in matches}

            if is_advanced_rv32i5_tier(project_id) and name == "mem_stage":
                previous_wb_names = {
                    "memwb_rd": "wb_rd",
                    "memwb_reg_write": "wb_reg_write",
                    "memwb_fwd_data": "wb_data",
                }
                for match in matches:
                    if match.group(1) != "input":
                        continue
                    preferred = previous_wb_names.get(match.group(2))
                    if not preferred:
                        continue
                    canonical = preferred
                    suffix = 2
                    while canonical in used and canonical != match.group(2):
                        canonical = f"{preferred}_{suffix}"
                        suffix += 1
                    spans.append((match.start(2), match.end(2), canonical))
                    renamed.add((match.start(2), match.end(2)))
                    used.add(canonical)
                    normalized_interfaces = True

            for port_name, group in by_name.items():
                if len(group) < 2:
                    continue
                directions = {match.group(1) for match in group}
                if "input" in directions and "output" in directions:
                    keep = next(match for match in group if match.group(1) == "output")
                    rename_matches = [match for match in group if match is not keep]
                else:
                    rename_matches = group[1:]
                for match in rename_matches:
                    span = (match.start(2), match.end(2))
                    if span in renamed:
                        continue
                    direction = match.group(1)
                    prefix = "fwd_" if direction == "input" else "out_"
                    canonical = prefix + port_name
                    suffix = 2
                    while canonical in used:
                        canonical = f"{prefix}{port_name}_{suffix}"
                        suffix += 1
                    used.add(canonical)
                    spans.append((match.start(2), match.end(2), canonical))
                    renamed.add(span)
                    normalized_interfaces = True
            for start, end, replacement in reversed(spans):
                interfaces = interfaces[:start] + replacement + interfaces[end:]
        clean_modules.append(
            {
                "name": name,
                "file": file,
                "description": str(item.get("description") or "")[:500],
                "interfaces": interfaces,
            }
        )
    top_module = payload.get("top_module") or clean_modules[0]["name"]
    if not isinstance(top_module, str) or top_module not in seen_names:
        raise ValueError("Planner 的 top_module 不在 modules 中")
    notes = str(payload.get("notes") or "")[:2000]
    if normalized_interfaces:
        notes += "\nCanonicalized duplicate module port names in interfaces; these normalized interfaces are authoritative and Coder must use them."
    if project_id and is_advanced_rv32i5_tier(project_id):
        notes += " Advanced mem_stage WB-forward inputs use wb_rd/wb_reg_write/wb_data; current MEM/WB outputs keep memwb_* names."
    return {
        "project_name": str(payload.get("project_name") or "agent_project")[:100],
        "top_module": top_module,
        "modules": clean_modules,
        "notes": notes[:3000],
    }


def validate_patch_files(payload: dict[str, Any], plan: dict[str, Any]) -> dict[str, str]:
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("Patch Agent 没有返回 files 列表")
    allowed = {module["file"] for module in plan["modules"]}
    clean: dict[str, str] = {}
    for item in files:
        if not isinstance(item, dict):
            raise ValueError("Patch Agent 的 file 条目格式无效")
        path = item.get("path")
        content = item.get("content")
        normalized = path.strip().replace("\\", "/") if isinstance(path, str) else ""
        if normalized not in allowed:
            raise ValueError(f"Patch Agent 返回了计划之外的文件：{path}")
        if not isinstance(content, str) or "module" not in content:
            raise ValueError(f"Patch Agent 为 {path} 返回的内容不是 RTL")
        clean[normalized] = content
    return clean


def combine_files(files: dict[str, str]) -> str:
    body = "\n\n".join(f"// file: {path}\n{content}" for path, content in files.items())
    # Catch undeclared implicit nets that can silently become 1-bit wires in simulation/Yosys.
    return "`default_nettype none\n" + body + "\n`default_nettype wire\n"


def trace_mismatches(report: dict[str, Any]) -> list[str]:
    messages: list[str] = []
    for row in report.get("trace") or []:
        differences = []
        for key, value in row.items():
            if not key.startswith("expected_"):
                continue
            actual_key = key.removeprefix("expected_")
            actual = row.get(actual_key)
            if actual is None:
                actual = row.get(f"out_{actual_key}")
            if actual is not None and str(actual) != str(value):
                differences.append(f"{actual_key}={actual} (expected {value})")
        if differences:
            label = row.get("event") or row.get("case") or "sample"
            messages.append(f"cycle {row.get('cycle', '?')} · {label}: " + "，".join(differences))
    return messages[:12]


def report_feedback(report: dict[str, Any] | None, *, project_id: str | None = None) -> str:
    if report is None:
        return "Verification has not run for the previous round."
    if report.get("passed"):
        return "The previous teacher TB passed; preserve current behavior and finish the remaining steps."
    lines = [report_summary(report)]
    mismatches = trace_mismatches(report)
    if mismatches:
        lines.append("Failing cycles:")
        lines.extend(f"- {item}" for item in mismatches[:12])
    suites = [
        item.get("name") for item in (report.get("test_suites") or [])
        if item.get("name") and not item.get("passed") and not item.get("skipped")
    ]
    if suites:
        lines.append("Failing suites: " + ", ".join(suites))
    checks = report.get("checks") or []
    if report.get("stage") == "simulation":
        stdout = str(report.get("stdout") or "").strip()
        stderr = str(report.get("stderr") or "").strip()
        if stdout:
            lines.append("Captured simulator stdout (tail):")
            lines.append(stdout[-5000:])
        if stderr:
            lines.append("Captured simulator stderr (tail):")
            lines.append(stderr[-3000:])
        if report.get("timed_out"):
            lines.append(f"Simulator timed out after {report.get('timeout_seconds', 'unknown')} seconds.")
    if checks:
        lines.append("Failed checks:")
        lines.extend(f"- {item.get('name')}: {item.get('detail', '')}".rstrip(": ") for item in checks[:20])
        if len(checks) > 20:
            lines.append(f"- ... {len(checks) - 20} additional failed checks omitted")
        timeout_count = sum("等待 halted 超时" in str(item.get("detail") or "") for item in checks)
        if project_id == "rv32i5" and report.get("timed_out"):
            lines.append(
                "L0 timeout triage: the report establishes only that simulation exceeded the wall-clock limit. "
                "Use captured stdout/stderr if present; otherwise do not infer PC progress or an ECALL stall. "
                "Check both the valid/ECALL path through IF/ID→ID/EX→EX/MEM→MEM/WB→WB and zero-delay "
                "combinational feedback that can stop simulation time. L0 has zero-wait imem/dmem; do not "
                "propose ready/valid, cache refill, or predictor logic."
            )
        elif timeout_count >= 2:
            lines.append(
                "HALT-TIMEOUT 诊断提示：多个测试都等到 halted 超时；"
                "请检查 ECALL 在 ID→EX→MEM→WB 的有效位传递、WB halted/exit_code 更新、"
                "IF 停止取年轻指令但允许在途指令排空，以及同步复位；"
                "不要只修单个数据通路。"
            )
    if report.get("stage") == "simulation" and checks and project_id != "rv32i5":
        joined = "\n".join(f"{item.get('name')}: {item.get('detail', '')}" for item in checks)
        if "等待 halted 超时" in joined:
            lines.append(
                "HALT-TIMEOUT: 先检查单拍 resp_valid 是否被 wait 标志漏采、stall 时 IF/ID/ID-EX valid 是否被清、"
                "以及 ECALL 是否在 ID 冻结时被丢弃；不要先只改 Cache 数据通路。"
            )
        if "retire pc/instruction does not match" in joined.lower() or "退休" in joined or "retire" in joined.lower():
            lines.append(
                "L1 RETIRE/IF TRIAGE: 对照最早退休 PC/insn 错位与同周期 IF/cache 事件。检查请求保存 PC、响应恰好消费一次、redirect epoch 丢弃错误路径，以及 stall 同拍 response 是否覆盖 IF/ID。没有 response-ready 时必须用 skid buffer；stall 时保持整个 IF/ID tuple。"
            )
        if "cache_line_conflict" in joined or "cache" in joined.lower() or "refill" in joined.lower():
            lines.append(
                "L1 CACHE TRIAGE: 分解 tag/index/word offset；检查 miss 是否按 base/base+4/base+8/base+12 四个独立 ready 接受事务填充 word0..3，仅四字齐全后置 valid，命中使用 saved offset，store merge 尊重 byte-enable 且只 write-through 一次。区分总线事务数与架构访存数，定位第一个错误行/字。"
            )
        if "cache_instruction_reuse" in joined or "imem 请求" in joined or "I-memory request changed" in joined:
            lines.append(
                "ICACHE/REFILL: refill 期间 imem_valid/addr 必须保持到 imem_ready；不要 abort 在途 refill；"
                "完成后安装 line，仅用 epoch 抑制过期 response。"
            )
    if report.get("stage") == "compile":
        detail = (report.get("stderr") or report.get("stdout") or "").strip()
        if detail:
            lines.append("Compiler output (tail):")
            lines.append(detail[-3000:])
    return "\n".join(lines)


def project_feedback(files: dict[str, str], plan: dict[str, Any], report: dict[str, Any], *, project_id: str | None = None) -> str:
    lines = [report_summary(report), "当前项目文件："]
    lines.extend(f"- {path} ({len(content)} chars)" for path, content in files.items())
    lines.append("计划模块：")
    lines.extend(f"- {module['name']} -> {module['file']}" for module in plan["modules"])
    lines.append("")
    lines.append(report_feedback(report, project_id=project_id))
    return "\n".join(lines)
