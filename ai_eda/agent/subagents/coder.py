"""Coder 子 Agent：按计划逐文件生成 RTL。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from ai_eda.rtl.runner import extract_rtl
from ai_eda.agent.skills.rv32i5_contract import is_advanced_rv32i5_tier

from .base import SubAgent
from .l1_memory import build_l1_memory_preflight, render_l1_memory
from .common import RV32I_L0_PIPELINE_CONTRACT, RV32I_L1_CODE_PATTERNS, RV32I_PIPELINE_CHECKLIST, extract_json_payload, safe_project_path, validate_patch_files
from .l1_preflight import _l1_hazard_epoch_preflight, _l1_icache_same_cycle_preflight, repair_l1_flush_epoch, repair_l1_icache_geometry_from_preflight, repair_l1_icache_hit_latency, repair_l1_pipeline_integration


L0_AUDIT_SYSTEM = """You are a run-local RV32I RTL semantic reviewer and patcher. Review only the supplied current run's frozen Spec, Plan, and generated RTL. Do not use external or historical implementations. Check end-to-end behavior across decode, pipeline registers, execute, memory, forwarding, writeback, and top-level wiring. In particular verify all RV32I base integer ALU operations and signed/unsigned comparisons; I/S/B/U/J immediate construction; LUI=U-immediate and AUIPC=PC+U-immediate; JAL/JALR target and PC+4 link writeback; loads/stores, byte lanes and sign extension; EX/MEM priority over the registered MEM/WB final writeback path; load-use stall/flush; branch redirect; and ECALL drain/commit. Treat every datapath/control field as requiring an actual consumer, not merely a declaration. Compare the real RTL module ports and named top-level connections.
Return JSON only: {"findings":[{"severity":"critical|major|minor","files":[string],"evidence":string,"required_change":string}],"files":[{"path":string,"content":string}],"notes":string}. If there is no concrete defect, return empty findings and files. If a concrete defect is found, return complete contents for only the smallest set of changed files (at most four), with each change directly fixing a cited finding. Never return unchanged files. Preserve every frozen port and do not weaken or bypass the Spec. Do not claim simulation or synthesis results."""

RTL_CODE_JSON_SYSTEM = """You are a digital IC design engineer. Follow the user specification exactly.
Return one JSON object with exactly one key: {"rtl": "..."}. The rtl value must contain
the complete synthesizable SystemVerilog source for the requested module, with no Markdown
fences, commentary, or additional modules. Preserve the exact frozen port list. Do not
redeclare ports, create multiple drivers, or leave identifiers undeclared."""


def _extract_coder_rtl(answer: str) -> str:
    # DeepSeek may prepend reasoning even when response_format=json_object is set.
    # Decode the final complete object carrying the required rtl key instead of
    # letting braces in the reasoning text poison generic first-object parsing.
    decoder = json.JSONDecoder()
    candidates = list(re.finditer(r"\{\s*\"rtl\"\s*:", answer))
    for match in reversed(candidates):
        try:
            payload, _ = decoder.raw_decode(answer[match.start():])
        except json.JSONDecodeError:
            continue
        rtl = payload.get("rtl") if isinstance(payload, dict) else None
        if isinstance(rtl, str) and rtl.strip():
            return extract_rtl(rtl)
    payload = extract_json_payload(answer)
    rtl = payload.get("rtl")
    if not isinstance(rtl, str) or not rtl.strip():
        raise ValueError("Coder JSON must contain a non-empty string field named rtl")
    return extract_rtl(rtl)


L1_AUDIT_SYSTEM = '''You are a run-local semantic RTL reviewer for this newly generated L1 RV32I pipeline and caches. Use only this run's Spec, Plan and RTL. Inspect earliest causal paths: IF request/response/PC pairing, response loss or overwrite during stall, redirect epoch (flush_epoch_next must hold absent redirect or halt-pending entry and advance exactly once per event), I-cache accepted hits must respond on the following cycle (never before the acceptance edge), cache 4-word refill and saved word offset, D-cache write-allocate/store merge/write-through, pipeline valid/forwarding, retirement, ECALL and halt. Check each accepted response is consumed exactly once; with no response-ready input, a response concurrent with stall must be buffered and may not overwrite a valid IF/ID tuple. Identify only defects proven by exact supplied RTL expressions and cite the conflicting Spec rule. Do not return complete-file rewrites. For every proven defect, return a minimal exact search/replace edit. Return JSON only:
{"findings":[{"severity":"critical|major|minor","files":[...],"evidence":"exact expression and rule","required_change":"minimal change"}],"edits":[{"path":"exact Plan path","search":"exact unique source snippet","replace":"replacement snippet","reason":"finding id"}],"notes":"..."}
Each edit search must occur exactly once in supplied current RTL; replacements must be minimal. Use no complete-file output and no unchanged files. Return at most 4 findings and 4 exact edits touching at most four files. Keep each evidence and required_change to one concise sentence, and notes under 120 characters. Output only the required JSON keys; no prose or extra fields. If no provable source defect exists, return empty findings and edits. Preserve all ports and do not claim tests or synthesis were run.'''



def _architecture_block(plan: dict) -> str:
    architecture = plan.get("architecture")
    if not isinstance(architecture, dict):
        return ""
    parameters = architecture.get("parameters") or {}
    directives = architecture.get("coder_directives") or []
    reference = architecture.get("reference_structure") or {}
    return (
        "\n\nPlanner Skill 预评估架构参数（直接来自 Python Skill，必须严格遵守）：\n"
        + json.dumps(parameters, ensure_ascii=False, indent=2)
        + "\n\nCoder 指令：\n"
        + "\n".join(f"- {item}" for item in directives)
        + "\n\n参考结构：\n"
        + json.dumps(reference, ensure_ascii=False, indent=2)
        + "\n"
    )


_MODULE_SECTIONS = {
    "rv32i5": ("## 1.", "## 2.", "## 3.", "## 4.", "## A.", "## B.", "## C.", "## E."),
    "if_stage": ("## 3.", "## 4.", "## 7.", "## A.", "## B.", "## C."),
    "id_stage": ("## 4.", "## 5.", "## 6.", "## 7.", "## C."),
    "ex_stage": ("## 5.", "## 6.", "## 7.", "## C."),
    "mem_stage": ("## 3.", "## 5.", "## 6.", "## 7.", "## A.", "## B.", "## C."),
    "wb_stage": ("## 4.", "## 7.", "## A.", "## C."),
    "hazard_unit": ("## 4.", "## 7.", "## A.", "## B.", "## C."),
    "forwarding_unit": ("## 5.", "## 6.", "## 7."),
    "branch_predictor": ("## 5.", "## 7.", "## C."),
    "icache": ("## 3.", "## 4.", "## A.", "## B."),
    "dcache": ("## 3.", "## 4.", "## 5.", "## 6.", "## A.", "## B."),
    "alu": ("## 5.", "## 6."),
}


def _module_spec_excerpt(spec: str, module_name: str, project_id: str) -> str:
    """Pass only relevant module requirement slices to avoid huge cache prompts."""
    if not is_advanced_rv32i5_tier(project_id):
        return spec
    if module_name in {"icache", "dcache"}:
        wanted = {
            "icache": ("## 3.1", "## 4.", "## A.0", "## A.1", "## A.3", "## A.4", "## A.5", "## B.1", "## B.4"),
            "dcache": ("## 3.2", "## 4.", "## 6.3", "## A.0", "## A.1", "## A.3", "## A.4", "## A.5", "## B.1", "## B.2", "## B.4"),
        }[module_name]
        headings = re.split(r"(?m)(?=^#{2,3} )", spec)
        selected = [part for part in headings if any(part.startswith(h) for h in wanted)]
        return "L1 cache module requirements (verbatim slices from frozen Spec):\n\n" + "\n".join(selected)
    parts = re.split(r"(?m)(?=^## )", spec)
    intro = parts[0] if parts else ""
    prefixes = _MODULE_SECTIONS.get(module_name, ("## 1.", "## 9."))
    chosen = [part for part in parts[1:] if any(part.startswith(prefix) for prefix in prefixes)]
    return intro + "\n" + "\n".join(chosen)


def _module_header(content: str) -> str:
    start = re.search(r"\bmodule\s+[A-Za-z_][A-Za-z0-9_$]*", content)
    if not start:
        return content[:1200]
    end = content.find(");", start.start())
    return content[start.start():end + 2] if end >= 0 else content[start.start():start.start() + 1800]


def _apply_l1_audit_edits(payload: dict, files: dict[str, str]) -> dict[str, str]:
    edits = payload.get("edits")
    if not isinstance(edits, list) or not edits:
        raise ValueError("L1 audit must return a non-empty edits array")
    updated = dict(files)
    touched: set[str] = set()
    for item in edits:
        if not isinstance(item, dict):
            raise ValueError("L1 audit edit entry is invalid")
        path = str(item.get("path") or "").replace(chr(92), "/")
        search, replacement = item.get("search"), item.get("replace")
        if path not in updated:
            raise ValueError(f"L1 audit edit path is outside this run's generated RTL: {path}")
        if not isinstance(search, str) or not search or not isinstance(replacement, str) or search == replacement:
            raise ValueError(f"L1 audit edit for {path} needs distinct exact search/replace strings")
        count = updated[path].count(search)
        if count != 1:
            raise ValueError(f"L1 audit exact search for {path} matched {count} times")
        updated[path] = updated[path].replace(search, replacement, 1)
        touched.add(path)
    return {path: updated[path] for path in touched if updated[path] != files[path]}


class CoderAgent(SubAgent):
    name = "coder"
    title = "03 · Coder"
    node_type = "coder"
    # RTL 生成同样属于工具型输出。L1/L2 的 Plan+Spec 很长，思考模式可能把
    # 60k 输出预算全部消耗在 reasoning 上，导致没有 RTL 文本。默认关闭思考，
    # 把预算留给完整的 SystemVerilog 文件。
    MODEL_OPTIONS = {"thinking": False}

    def run(
        self,
        planner_handoff: Path,
        *,
        existing_files: dict[str, str] | None = None,
        start_module: str | None = None,
    ) -> Path:
        incoming = self.runtime.read_handoff(planner_handoff)["payload"]
        artifacts = incoming.get("artifacts") or {}
        spec_ref = artifacts.get("spec")
        plan_ref = artifacts.get("plan")
        if not isinstance(spec_ref, str) or not isinstance(plan_ref, str):
            raise ValueError("Planner → Coder handoff 缺少 Spec 或 Plan artifact")
        effective_spec = self.runtime.read_text_artifact(spec_ref)
        plan = self.runtime.read_json_artifact(plan_ref)
        if not isinstance(plan, dict):
            raise ValueError("Plan artifact 格式无效")
        project_id = str((self.runtime.options.get("project") or {}).get("id") or "")
        if project_id == "rv32i5":
            project_checklist = "\n\n" + RV32I_L0_PIPELINE_CONTRACT
        elif is_advanced_rv32i5_tier(project_id):
            project_checklist = "\n\n" + RV32I_PIPELINE_CHECKLIST + "\n\n" + RV32I_L1_CODE_PATTERNS
        else:
            project_checklist = ""
        files: dict[str, str] = {}
        preflight_audit: dict = {"status": "not_run", "passes": [], "changed_paths": [], "retry_note": ""}
        existing = existing_files or {}
        modules = list(plan["modules"])
        if project_id == "rv32i5":
            # Generate leaf/stage modules first and the integration top last. The
            # top-level Coder call can then inspect the exact RTL it must instantiate.
            l0_order = {name: index for index, name in enumerate((
                "hazard_unit", "forwarding_unit", "if_stage", "id_stage",
                "ex_stage", "mem_stage", "wb_stage", "rv32i5",
            ))}
            modules.sort(key=lambda item: l0_order.get(item.get("name"), len(l0_order)))
        elif is_advanced_rv32i5_tier(project_id):
            # Build every leaf and pipeline stage before the integration top so its
            # named connections are grounded in the exact same-run module ports.
            advanced_order = {name: index for index, name in enumerate((
                "hazard_unit", "forwarding_unit", "branch_predictor", "icache", "dcache",
                "if_stage", "id_stage", "ex_stage", "mem_stage", "wb_stage", "rv32i5",
            ))}
            modules.sort(key=lambda item: advanced_order.get(item.get("name"), len(advanced_order)))
        start_index = 0
        if start_module:
            for index, module in enumerate(modules):
                if module.get("name") == start_module:
                    start_index = index
                    break
        architecture_block = _architecture_block(plan)
        for index, module in enumerate(modules):
            if index < start_index and module["file"] in existing:
                files[module["file"]] = existing[module["file"]]
                continue
            integration_context = ""
            if is_advanced_rv32i5_tier(project_id):
                current_name = module.get("name")
                if current_name == plan.get("top_module"):
                    generated_dependencies = [(path, content) for path, content in files.items() if path != module.get("file")]
                    if generated_dependencies:
                        integration_context = (
                            "\n\n本 run 已生成模块的真实 module 端口头（只提供接口，不复制实现正文）。顶层必须严格按这些端口名/方向/位宽连接：\n"
                            + "\n\n".join(f"### {path}\n{_module_header(content)}" for path, content in generated_dependencies)
                        )
            if project_id == "rv32i5":
                module_file = {item.get("name"): item.get("file") for item in modules}
                dependencies = {
                    "id_stage": ("if_stage",),
                    "ex_stage": ("id_stage", "forwarding_unit"),
                    "mem_stage": ("ex_stage",),
                    "wb_stage": ("mem_stage",),
                }
                current_name = module.get("name")
                if current_name == "rv32i5":
                    dependency_paths = set(files)
                else:
                    dependency_paths = {
                        module_file[name]
                        for name in dependencies.get(current_name, ())
                        if name in module_file and module_file[name] in files
                    }
                generated_dependencies = [
                    (path, content) for path, content in files.items()
                    if path in dependency_paths and path != module.get("file")
                ]
                if generated_dependencies:
                    integration_context = (
                        "\n\n本 run 中已生成的直接依赖 RTL（只能读取并遵守其真实时序/数据路径；"
                        "不得修改这些文件；顶层实例必须显式使用命名端口连接）：\n"
                        + "\n\n".join(
                            f"### {path}\n```systemverilog\n{content}\n```"
                            for path, content in generated_dependencies
                        )
                    )
            advanced_top_rules = ""
            if is_advanced_rv32i5_tier(project_id) and module.get("name") == plan.get("top_module"):
                advanced_top_rules = (
                    "\nL1/L2 顶层单驱动规则：子模块 output 不要直接连接到顶层 output logic 端口。先连接到顶层内部 wire/logic，再由唯一的连续 assign 驱动外部 output；每个顶层 output 只能有一个驱动源，禁止同时由子模块端口和 always/assign 驱动。特别检查 imem_valid/imem_addr/dmem_valid/dmem_addr。\n"
                    "复位期间 dmem_valid 必须在组合路径上被 rst_n 屏蔽。\n"
                    "所有内部级间 net 只能有一个驱动者：子模块 output 各自接到唯一内部 net，不得又在 top 的 assign/always 中驱动；同一个实例每个 formal port 只绑定一次，不能把 output 接到已由其它模块驱动的 net。I-cache 与 D-cache 的外存请求通路保持分离，各自请求信号不要短接或重复驱动。\n"
                )
            if project_id == "rv32i5_predict":
                advanced_top_rules += (
                    "L2 顶层接口专项审计：对照本 run 已生成的每个子模块 module 声明逐项写命名端口；每个 formal port 在同一实例中只能绑定一次，绝不可把同一级间 net 同时接到同一实例的 input 与 output。EX/MEM、MEM/WB 级间数据使用方向明确且唯一的内部 net。"
                    "hazard_unit 需要 branch redirect target 时，只能连接 Plan 与 EX 模块中真实声明的 actual next-PC 信号；若 Plan 未声明则先改为完整协调的 Plan/RTL 接口，禁止在 hazard_unit 中猜信号名。"
                    "复位释放后必须能启动首个 I-cache 请求，不得依赖 redirect 才开始取指；检查 request/response 的 valid-ready 顺序、PC 与响应配对、branch redirect target、halt 停机和所有 pipeline valid。生成前检查所有实例端口均存在、无重复绑定、无重复 net 声明。\n"
                )
            l0_top_rules = ""
            if project_id == "rv32i5" and module.get("name") == "rv32i5":
                l0_top_rules = (
                    "\n顶层集成专项检查：逐个核对七个子模块的真实 module 声明与实例命名端口；"
                    "不得使用 .*；不得遗留未驱动的控制输入或未连接的有效输出。"
                    "把 id_stage 的 x10_value 直接连到 wb_stage；把 wb_stage 的 halted 回连到 if_stage；"
                    "确保 redirect、stall、flush、valid 与流水寄存器的方向符合 Plan。"
                    "不要在顶层重复实现子模块内部的寄存器堆、ALU 或访存逻辑。\n"
                )
            cache_response_rules = ""
            if is_advanced_rv32i5_tier(project_id) and module.get("name") in {"icache", "dcache"}:
                cache_response_rules = (
                    "\n\nL1 CACHE RESPONSE TIMING HARD RULE: the fixed teacher memory can assert mem_resp_valid in the same cycle as a refill request's mem_req_valid && mem_req_ready. At that acceptance edge, consume the response even when the old pending register is 0; otherwise the pulse is lost. If no same-cycle response exists, set the pending bit and wait. This course ICache has 16-byte lines: tag=addr[31:8], index=addr[7:4], word select=addr[3:2], aligned line base={addr[31:4],4'b0000}. Before each beat is accepted, mem_req_addr must already be line_base + 4*refill_word; updating the address on the acceptance edge is too late because the memory samples the old address. Advance the next address when consuming the preceding response, or derive it from a held refill_word. Hold address/valid stable through backpressure. Do not write a pending-only response branch that misses same-cycle handshakes.\n"
                )
            fetch_startup_rules = ""
            if is_advanced_rv32i5_tier(project_id) and module.get("name") == "if_stage":
                fetch_startup_rules = (
                    "\n\nL1 取指启动/响应守恒硬约束：复位令 fetch PC=0、req address=0、pending=1，释放后启动地址0请求；地址与 valid 在 ready 接受前保持稳定。cpu_req_ready 只接受请求，不代表 instruction response；仅 cpu_resp_valid 携带指令，必须与发出请求时保存的 PC 配对，每个响应恰好一次推进到 IF/ID 或被 redirect epoch 明确丢弃。接口没有 cpu_resp_ready，所以 cpu_resp_valid 与 stall 同拍时绝不能写 IF/ID：保持现有 IF/ID valid/PC/insn 不变，将新响应及 saved PC 放入一项 skid buffer；stall 解除时按序送出缓冲项，支持同拍 drain/refill 或停止发新请求以避免溢出。逐拍推演 reset、首请求、hit、四字 miss、response 与 load-use/D-cache stall 同拍、branch redirect、ECALL drain。\n"
                )
            module_plan_context = {
                "project_name": plan.get("project_name"),
                "top_module": plan.get("top_module"),
                "module": module,
                "planner_notes": plan.get("notes", ""),
            }
            module_spec = _module_spec_excerpt(effective_spec, str(module.get("name") or ""), project_id)
            module_memory = ""
            if is_advanced_rv32i5_tier(project_id):
                module_name = str(module.get("name") or "")
                if module_name == "if_stage":
                    memory_query = "first fetch if_req_pending imem_valid response retire stall redirect"
                elif module_name in {"rv32i5", "hazard_unit"}:
                    memory_query = "response retire halt stall redirect exit_code flush_epoch hold increment once"
                elif module_name == "icache":
                    memory_query = "icache hit response acceptance edge following cycle flush_epoch hold four beat refill mem_resp_valid"
                elif module_name == "dcache":
                    memory_query = "cache refill mem_resp_valid byte lane write_allocate store merge"
                elif module_name == "id_stage":
                    memory_query = "immediate decode exit_code ECALL debug x10"
                elif module_name == "ex_stage":
                    memory_query = "ALU funct3 funct7 immediate LUI AUIPC forwarding writeback"
                elif module_name == "mem_stage":
                    memory_query = "load store byte lane signed immediate writeback mem_pc_q mem_pc_plus4_q mem_insn_q mem_rd_q mem_reg_write_q mem_is_ecall_q u_mem hierarchical state"
                elif module_name == "wb_stage":
                    memory_query = "exit_code x10 halted ECALL commit"
                else:
                    memory_query = f"{module.get('description', '')} {module_spec}"
                module_memory = "\n\n" + render_l1_memory(
                    f"{memory_query} {module.get('description', '')} {module_spec}",
                    limit=3,
                    include_observations=False,
                )
            prompt = (
                f"请实现项目中模块 `{module['name']}`，写入文件 `{module['file']}`。"
                "只输出该文件的完整 SystemVerilog RTL，不要输出 Markdown 围栏或解释。\n\n"
                "项目计划（必须严格遵守 modules[].interfaces 的端口名/方向/位宽；"
                "跨模块信号在该模块中也必须使用同一套名称和宽度，不能自行改名或增删端口）。\n"
                + architecture_block
                + "语法自检：端口列表已经声明的 output/input 信号不要在模块体内再次用 logic/wire 声明；"
                "模块头中每个端口名必须唯一，禁止一个标识符同时定义为 input 和 output；检查模块体内声明与端口无重名、多驱动。此外，模块内每个内部信号只声明一次；顶层流水级间信号在声明区集中声明一次，后续只连接实例，不要在模块其他位置重复声明 ex_mem_*、mem_wb_*、halted 等已存在标识符。"
                "L0 mem_stage 的旧 WB 前递输入使用 wb_rd/wb_reg_write/wb_data，新 MEM/WB 寄存器输出使用 memwb_rd/memwb_reg_write/memwb_wb_data。\n"
                f"{json.dumps(module_plan_context, ensure_ascii=False, indent=2)}\n\n"
                f"本模块相关 Spec：\n{module_spec}\n\n"
                f"本模块说明：{module['description']}\n本模块接口契约：{module['interfaces']}"
                + project_checklist
                + module_memory
                + l0_top_rules
                + advanced_top_rules
                + fetch_startup_rules
                + cache_response_rules
                + integration_context
            )
            event = self.runtime.begin_event(
                "coder", self.node_type, f"{self.title} · {module['name']}", prompt
            )
            module_options = dict(self.MODEL_OPTIONS)
            if project_id == "rv32i5_cache":
                module_options["temperature"] = 0.0
                module_options["thinking"] = False
            if module.get("name") in {"icache", "dcache"}:
                # Cache RTL is large; honor the configured 60k run budget.
                module_options["max_tokens"] = min(int(self.runtime.options.get("max_tokens", 60000)), 60000)
            result = self.runtime.call_model(
                event, prompt, RTL_CODE_JSON_SYSTEM, model_options=module_options, json_mode=True
            )
            rtl = _extract_coder_rtl(result.get("answer") or "")
            hard_checks = []
            if module.get("name") == "hazard_unit" and "clk" not in module.get("interfaces", "") and re.search(r"always_ff|posedge|negedge", rtl):
                hard_checks.append("hazard_unit has no clk port and MUST be purely combinational; remove all always_ff/posedge/negedge blocks and hidden state")
            if re.search(r"\blocalparam\s+(?:logic|bit|reg)\b|\bfor\s*\(\s*(?:int|integer)\b", rtl):
                hard_checks.append("the fixed synthesis uses Yosys 0.9: replace typed localparam logic/bit/reg declarations with untyped localparam [width] and declare loop integers at module scope")
            if hard_checks:
                correction = prompt + "\n\nHARD CHECKS — correct every item before returning the complete module:\n- " + "\n- ".join(hard_checks)
                result = self.runtime.call_model(event, correction, RTL_CODE_JSON_SYSTEM, model_options=self.MODEL_OPTIONS, json_mode=True)
                rtl = _extract_coder_rtl(result.get("answer") or "")
                if module.get("name") == "hazard_unit" and "clk" not in module.get("interfaces", "") and re.search(r"always_ff|posedge|negedge", rtl):
                    # Keep the run alive so the Tester/Diagnoser can report and repair the exact RTL defect.
                    pass
            if not rtl.strip() or "module" not in rtl:
                raise ValueError(f"Coder 没有为 {module['name']} 生成有效 RTL")
            target = safe_project_path(self.runtime.run_dir, module["file"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(rtl, encoding="utf-8")
            files[module["file"]] = rtl
            artifact_dir = self.runtime.run_dir / f"step-{event['step']:02d}-{event['node_id']}"
            (artifact_dir / "generated.sv").write_text(rtl, encoding="utf-8")
            self.save_context(plan_ref=plan_ref, last_file=self.runtime.artifact_ref(target))
            self.finish(
                event,
                "info",
                response=f"Wrote {module['file']} ({len(rtl)} chars).",
                rtl=rtl,
                reasoning=event.get("reasoning"),
                usage=event.get("usage"),
            )
        if project_id == "rv32i5" or is_advanced_rv32i5_tier(project_id):
            audit_label = "L0" if project_id == "rv32i5" else "L1"
            audit_system = L0_AUDIT_SYSTEM if audit_label == "L0" else L1_AUDIT_SYSTEM
            audit_limit = 4 if audit_label == "L0" else 10
            audit_prompt = (
                f"Run-local preflight: audit and, only for concrete defects, minimally patch this newly generated {audit_label} design before the first teacher TB run. "
                "Use no information outside the following Spec, Plan, and RTL from this run.\n\n"
                f"Spec:\n{effective_spec}\n\n"
                f"Plan:\n{json.dumps(plan, ensure_ascii=False, indent=2)}\n\n"
                "Generated RTL files:\n"
                + "\n\n".join(f"### {path}\n```systemverilog\n{content}\n```" for path, content in files.items())
                + "\n\nReturn the required JSON. Keep file changes minimal and evidence-linked."
            )
            memory_preflight = None
            behavioral_errors: list[str] = []
            if audit_label == "L1":
                memory_preflight = build_l1_memory_preflight(files, plan)
                icache_source = files.get("rtl/icache.sv")
                if isinstance(icache_source, str):
                    behavioral_errors = _l1_icache_same_cycle_preflight(icache_source)
                memory_preflight["icache_same_cycle_behavioral_preflight"] = {
                    "status": "failed" if behavioral_errors else "passed",
                    "errors": behavioral_errors[:8],
                    "scope": "four same-cycle refill beats, address order, returned word, installed-line hit",
                }
                audit_prompt = (
                    "L1 run-local deterministic structural and behavioral preflight. "
                    "Historical inputs contain abstract rules only; no historical RTL is read or reused.\n"
                    + json.dumps(memory_preflight, ensure_ascii=False, indent=2)
                )
                if behavioral_errors:
                    audit_prompt += (
                        "\n\nThe generated ICache failed a directed behavioral preflight before teacher TB. "
                        "Make a minimal exact edit to rtl/icache.sv only. Respect this fixed protocol: mem_resp_valid may be a one-cycle pulse in the same cycle as mem_req_valid && mem_req_ready; consume it on that edge even if the old pending bit is 0. Present refill addresses base,+4,+8,+12 before each corresponding handshake. If a request is accepted without a response, set pending and wait.\n"
                        "Preflight failure(s):\n" + "\n".join(behavioral_errors[:8]) + "\nCurrent ICache RTL:\n" + files.get("rtl/icache.sv", "")
                    )
                audit_modules = [
                    "rv32i5", "if_stage", "id_stage", "ex_stage", "mem_stage", "wb_stage",
                    "hazard_unit", "forwarding_unit", "icache", "dcache",
                ]
                selected_modules = [m for m in plan.get("modules", []) if isinstance(m, dict) and m.get("name") in audit_modules]
                audit_prompt += (
                    "\n\nMandatory semantic audit of THIS run (always execute, even when the cache micro-test passes). "
                    "Inspect flush_epoch_next hold/increment semantics and I-cache hit response timing (one cycle after acceptance), ISA result paths, ALU decode including signed/unsigned operations, I/S/B/U/J immediate construction, "
                    "LUI/AUIPC/JAL/JALR writeback, load/store alignment and byte lanes, load-use/forwarding age, IF response conservation and flush_epoch_next hold/increment semantics, "
                    "redirect/flush, cache refill and write-through, ECALL commit, and halted fetch freeze. Trace each value through "
                    "its real module ports and named top-level connections; a declared but unused signal is not implemented. "
                    "Use cross-run memory only as hypotheses; all edits must be proven against this run's RTL and frozen Spec.\n"
                    "Frozen Spec:\n" + effective_spec + "\n\nPlan interfaces:\n"
                    + json.dumps(selected_modules, ensure_ascii=False, indent=2)
                    + "\n\nCurrent-run RTL only:\n"
                    + "\n\n".join(f"### {m.get('file')}\n{files.get(str(m.get('file')), '')}" for m in selected_modules)
                )
            audit_title = "03 · Coder · L1 Behavioral Preflight" if audit_label == "L1" else "03 · Coder · Run-local RTL Audit"
            audit_event = self.runtime.begin_event(
                "coder", self.node_type, audit_title, audit_prompt
            )
            try:
                changed_paths: list[str] = []
                audit: dict = {}
                audit_result: dict = {}
                review_prompt = audit_prompt
                last_patch_error = ""
                audit_history: list[dict] = []
                for review_attempt in range(2 if audit_label == "L1" else 3):
                    audit_options = dict(self.MODEL_OPTIONS)
                    if audit_label == "L1":
                        audit_options["max_tokens"] = min(int(self.runtime.options.get("max_tokens", 60000)), 12000)
                        audit_options["temperature"] = 0.0
                        audit_options["thinking"] = False
                        audit_result = self.runtime.call_model(
                            audit_event, review_prompt, audit_system, model_options=audit_options, json_mode=True
                        )
                    else:
                        audit_result = self.runtime.call_model(
                            audit_event, review_prompt, audit_system, model_options=audit_options, json_mode=True
                        )
                    try:
                        audit = extract_json_payload(audit_result.get("answer") or "")
                    except ValueError as parse_error:
                        if audit_label != "L1" or review_attempt != 0:
                            raise
                        last_patch_error = f"L1 audit JSON parse failed: {str(parse_error)[:240]}"
                        audit_options["max_tokens"] = min(int(self.runtime.options.get("max_tokens", 60000)), 16000)
                        retry_prompt = (
                            "The prior L1 audit response was not valid JSON, likely because it was too verbose. "
                            "Return at most four concise proven findings and at most four exact search/replace edits; "
                            "each evidence/change must be one sentence. Output only the required JSON object.\n\n"
                            + audit_prompt
                        )
                        audit_result = self.runtime.call_model(
                            audit_event, retry_prompt, audit_system, model_options=audit_options, json_mode=True
                        )
                        audit = extract_json_payload(audit_result.get("answer") or "")
                    findings = audit.get("findings") or []
                    proposed_items = (audit.get("edits") if audit_label == "L1" else audit.get("files")) or []
                    audit_history.append({
                        "iteration": review_attempt + 1,
                        "findings": findings[:16],
                        "notes": str(audit.get("notes") or "")[:1600],
                        "proposed_edit_count" if audit_label == "L1" else "proposed_file_count": len(proposed_items),
                    })
                    if audit_label == "L1":
                        if not proposed_items:
                            if behavioral_errors:
                                geometry_repair = repair_l1_icache_geometry_from_preflight(files.get("rtl/icache.sv", ""), behavioral_errors)
                                if geometry_repair is not None:
                                    files["rtl/icache.sv"] = geometry_repair
                                    target = safe_project_path(self.runtime.run_dir, "rtl/icache.sv")
                                    target.parent.mkdir(parents=True, exist_ok=True)
                                    target.write_text(geometry_repair, encoding="utf-8")
                                    changed_paths.append("rtl/icache.sv")
                                    behavioral_errors = _l1_icache_same_cycle_preflight(geometry_repair)
                                    audit_history[-1]["spec_guard_repair"] = "corrected 16-byte ICache address geometry after word-offset micro-test evidence"
                                    audit_history[-1]["behavioral_preflight"] = "passed" if not behavioral_errors else behavioral_errors[:8]
                                    if not behavioral_errors:
                                        break
                            if behavioral_errors and review_attempt == 0:
                                last_patch_error = "behavioral preflight failed and the model returned no exact edits"
                                review_prompt = audit_prompt + "\n\nPrevious response did not repair the failed behavior. Return exact minimal edits now; use the required edits JSON schema and change executable logic, not comments.\n"
                                continue
                            if findings and review_attempt == 0:
                                last_patch_error = "L1 audit findings lacked exact edits on first response"
                                review_prompt = audit_prompt + "\n\nFindings from the previous response:\n" + json.dumps(findings, ensure_ascii=False) + "\nReturn minimal exact search/replace edits for every proven critical/major finding using the required JSON schema. Do not return full files.\n"
                                continue
                            if findings:
                                last_patch_error = "L1 audit findings without exact edits were deferred to Tester/Diagnoser/Patch Agent"
                            if behavioral_errors:
                                raise ValueError("Coder could not repair the ICache behavioral preflight: " + "; ".join(behavioral_errors[:4]))
                            break
                        try:
                            changed = _apply_l1_audit_edits(audit, files)
                            if not changed:
                                raise ValueError("L1 audit exact edits produced no RTL changes")
                            for path, content in changed.items():
                                target = safe_project_path(self.runtime.run_dir, path)
                                target.parent.mkdir(parents=True, exist_ok=True)
                                target.write_text(content, encoding="utf-8")
                                files[path] = content
                                changed_paths.append(path)
                        except ValueError as error:
                            last_patch_error = str(error)
                            review_prompt += (
                                f"\n\nPrevious edits rejected: {last_patch_error}. Return corrected exact edits only; "
                                "copy a unique source snippet verbatim. Never return complete RTL files."
                            )
                            continue
                        if behavioral_errors:
                            behavioral_errors = _l1_icache_same_cycle_preflight(files.get("rtl/icache.sv", ""))
                            if behavioral_errors:
                                geometry_repair = repair_l1_icache_geometry_from_preflight(files.get("rtl/icache.sv", ""), behavioral_errors)
                                if geometry_repair is not None:
                                    files["rtl/icache.sv"] = geometry_repair
                                    target = safe_project_path(self.runtime.run_dir, "rtl/icache.sv")
                                    target.parent.mkdir(parents=True, exist_ok=True)
                                    target.write_text(geometry_repair, encoding="utf-8")
                                    changed_paths.append("rtl/icache.sv")
                                    behavioral_errors = _l1_icache_same_cycle_preflight(geometry_repair)
                                    audit_history[-1]["spec_guard_repair"] = "corrected 16-byte ICache tag/index/word-select/aligned-base fields after offset micro-test evidence"
                            audit_history[-1]["behavioral_preflight"] = "passed" if not behavioral_errors else behavioral_errors[:8]
                            if behavioral_errors:
                                last_patch_error = "; ".join(behavioral_errors[:4])
                                review_prompt = (
                                    "The previous exact edit compiled but the directed ICache behavior is still wrong. "
                                    "Return a revised, minimal exact edit that makes the test pass, changing functional RTL logic only.\n"
                                    "Current failures:\n" + "\n".join(behavioral_errors[:8]) + "\nCurrent rtl/icache.sv:\n" + files.get("rtl/icache.sv", "")
                                )
                                continue
                        if review_attempt == 0:
                            module_by_file = {item.get("file"): item for item in plan.get("modules", []) if isinstance(item, dict)}
                            focused_spec = [
                                _module_spec_excerpt(effective_spec, str(module_by_file.get(path, {}).get("name") or ""), project_id)
                                for path in changed_paths
                            ]
                            review_prompt = (
                                "Second-pass compact run-local review. Check only if the cited edits fixed their findings and the directly changed modules still satisfy their interfaces. Do not broaden scope or rewrite files.\n"
                                f"Findings: {json.dumps(findings, ensure_ascii=False)}\n"
                                f"Relevant Spec slices: {json.dumps(focused_spec, ensure_ascii=False)}\n"
                                f"Plan interfaces: {json.dumps([{'name': m.get('name'), 'file': m.get('file'), 'interfaces': m.get('interfaces')} for m in plan.get('modules', []) if isinstance(m, dict)], ensure_ascii=False)}\n"
                                "Changed RTL:\n"
                                + "\n\n".join(f"### {path}\n{files[path]}" for path in changed_paths)
                            )
                            continue
                        break

                    proposed_items = audit.get("files") or []
                    if findings and not proposed_items:
                        last_patch_error = "review listed concrete findings but returned no RTL files"
                        review_prompt = (
                            audit_prompt
                            + "\n\nThe previous review identified these concrete findings but supplied no patch: \n"
                            + json.dumps(findings, ensure_ascii=False, indent=2)
                            + "\nNow implement minimal fixes. Return complete changed RTL files in files; do not repeat diagnosis only. "
                              "You may update internal module ports and all affected module connections, but keep the top-level interface unchanged. "
                              f"Patch at most {audit_limit} files, prioritizing the earliest high-severity correctness issue."
                        )
                        continue
                    if not proposed_items:
                        break
                    try:
                        proposed = validate_patch_files({"files": proposed_items}, plan)
                        if len(proposed) > audit_limit:
                            raise ValueError(f"{audit_label} preflight patch exceeds {audit_limit}-file limit")
                        changed = {path: content for path, content in proposed.items() if files.get(path) != content}
                        if not changed:
                            raise ValueError("preflight patch returned unchanged RTL")
                        for path, content in changed.items():
                            if path not in files:
                                raise ValueError(f"L0 preflight referenced a file not generated in this run: {path}")
                            target = safe_project_path(self.runtime.run_dir, path)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_text(content, encoding="utf-8")
                            files[path] = content
                            changed_paths.append(path)
                        break
                    except ValueError as error:
                        last_patch_error = str(error)
                        review_prompt = (
                            audit_prompt
                            + f"\n\nThe previous patch was rejected: {last_patch_error}. Findings were: \n"
                            + json.dumps(findings, ensure_ascii=False, indent=2)
                            + "\nReturn only valid, complete RTL files that differ from the supplied current files. "
                              f"Preserve the top-level interface and prioritize the earliest causal, most severe finding. Patch at most {audit_limit} files."
                        )
                if audit_label == "L1" and isinstance(memory_preflight, dict):
                    memory_preflight["icache_same_cycle_behavioral_preflight"] = {
                        "status": "failed" if behavioral_errors else "passed",
                        "errors": behavioral_errors[:8],
                        "scope": "four same-cycle refill beats, address order, returned word, installed-line hit",
                    }
                preflight_audit = {
                    "status": "completed",
                    "passes": audit_history,
                    "changed_paths": changed_paths,
                    "retry_note": last_patch_error,
                    "last_usage": audit_result.get("usage"),
                    **({"memory_preflight": memory_preflight} if memory_preflight is not None else {}),
                }
                if audit_label == "L1" and behavioral_errors:
                    raise ValueError("ICache behavioral preflight remains failing: " + "; ".join(behavioral_errors[:4]))
                self.finish(
                    audit_event,
                    "info",
                    response=json.dumps({"passes": audit_history, "changed_paths": changed_paths, "retry_note": last_patch_error}, ensure_ascii=False, indent=2),
                    findings=audit.get("findings", []),
                    audit_passes=audit_history,
                    changed_paths=changed_paths,
                    retry_note=last_patch_error,
                    usage=audit_result.get("usage"),
                    **({"memory_preflight": memory_preflight} if memory_preflight is not None else {}),
                )
            except Exception as error:
                preflight_audit = {"status": "failed", "passes": [], "changed_paths": [], "retry_note": str(error)[:1200]}
                self.finish(audit_event, "failed", error=f"Run-local RTL audit failed: {error}")
                # A proven behavioral failure must never be silently forwarded to
                # Tester after the focused Coder repair was exhausted or errored.
                if audit_label == "L1" and behavioral_errors:
                    raise

        if project_id == "rv32i5_cache":
            files, integration_audit = repair_l1_pipeline_integration(files)
            for path, content in files.items():
                target = safe_project_path(self.runtime.run_dir, path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            preflight_audit["pipeline_integration_audit"] = integration_audit
            files, epoch_repair = repair_l1_flush_epoch(files)
            if epoch_repair.get("changed"):
                for path, content in files.items():
                    target = safe_project_path(self.runtime.run_dir, path)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
            files, icache_hit_repair = repair_l1_icache_hit_latency(files)
            if icache_hit_repair.get("changed"):
                for path, content in files.items():
                    target = safe_project_path(self.runtime.run_dir, path)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content, encoding="utf-8")
            icache_errors = _l1_icache_same_cycle_preflight(files.get("rtl/icache.sv", ""))
            preflight_audit["icache_hit_latency_preflight"] = {
                "status": "passed" if not icache_errors else "failed",
                "repair": icache_hit_repair,
                "errors": icache_errors[:6],
                "scope": "hit response must be low before acceptance edge and pulse in the following cycle",
            }
            epoch_errors = _l1_hazard_epoch_preflight(files.get("rtl/hazard_unit.sv", ""))
            preflight_audit["flush_epoch_behavioral_preflight"] = {
                "status": "passed" if not epoch_errors else "failed",
                "repair": epoch_repair,
                "errors": epoch_errors[:6],
                "scope": "hold absent event; single increment on redirect and halt-pending entry",
            }
        if is_advanced_rv32i5_tier(project_id):
            # Compile against the fixed teacher TB before spending a simulation round.
            from ai_eda.agent.projects import get_project
            from ai_eda.agent.subagents.patch_agent import _files_for_compile_errors, _iverilog_compile_errors
            from .common import combine_files

            compile_project = self.runtime.options.get("project") or get_project(project_id)
            compile_history: list[dict] = []
            compile_errors = _iverilog_compile_errors(files, compile_project)
            for compile_attempt in range(2):
                if not compile_errors or any("preflight unavailable" in item for item in compile_errors):
                    break
                selected = _files_for_compile_errors(compile_errors, combine_files(files), set(files))
                if not selected:
                    selected = [
                        path for path in files
                        if any(tag in path for tag in ("rv32i5.sv", "mem_stage.sv", "id_stage.sv", "wb_stage.sv"))
                    ][:4]
                if not selected:
                    break
                selected_modules = [
                    {"name": module.get("name"), "file": module.get("file"), "interfaces": module.get("interfaces")}
                    for module in plan.get("modules", [])
                    if isinstance(module, dict) and module.get("file") in selected
                ]
                compile_prompt = (
                    "L1 same-run compile-only repair. Use ONLY current-run contracts, selected RTL, and exact Icarus diagnostics. "
                    "Do not use historical RTL. Repair compiler-proven errors with minimal exact edits; no dummy signals or interface changes. "
                    "For unresolved teacher hierarchy references, implement actual required held state, not a dummy alias.\n"
                    "Frozen Spec excerpt:\n" + _module_spec_excerpt(effective_spec, "mem_stage", project_id) + "\n"
                    + "Plan contracts:\n" + json.dumps(selected_modules, ensure_ascii=False, indent=2)
                    + "\nExact Icarus errors:\n" + json.dumps(compile_errors, ensure_ascii=False, indent=2)
                    + "\nSelected current-run RTL:\n"
                    + "\n\n".join(f"### {path}\n{files[path]}" for path in selected)
                    + "\n\nReturn JSON in the L1 audit schema with exact edits only."
                )
                compile_event = self.runtime.begin_event(
                    "coder", self.node_type, f"03 · Coder · L1 Compile Preflight {compile_attempt + 1}", compile_prompt
                )
                compile_options = dict(self.MODEL_OPTIONS)
                compile_options.update({
                    "max_tokens": min(int(self.runtime.options.get("max_tokens", 60000)), 10000),
                    "temperature": 0.0,
                    "thinking": False,
                })
                compile_result = self.runtime.call_model(
                    compile_event, compile_prompt, L1_AUDIT_SYSTEM,
                    model_options=compile_options, json_mode=True,
                )
                changed_paths: list[str] = []
                repair_note = ""
                try:
                    payload = extract_json_payload(compile_result.get("answer") or "")
                    patch = _apply_l1_audit_edits(payload, {path: files[path] for path in selected})
                    for path, content in patch.items():
                        files[path] = content
                        target = safe_project_path(self.runtime.run_dir, path)
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_text(content, encoding="utf-8")
                        changed_paths.append(path)
                    compile_errors = _iverilog_compile_errors(files, compile_project)
                except Exception as error:
                    repair_note = str(error)[:500]
                compile_history.append({
                    "iteration": compile_attempt + 1,
                    "errors": compile_errors[:12],
                    "changed_paths": changed_paths,
                    "repair_note": repair_note,
                    "usage": compile_result.get("usage"),
                })
                self.finish(
                    compile_event,
                    "info" if changed_paths else "warning",
                    response=json.dumps(compile_history[-1], ensure_ascii=False, indent=2),
                    compile_errors=compile_errors[:12],
                    changed_paths=changed_paths,
                    repair_note=repair_note,
                    usage=compile_result.get("usage"),
                )
                if not changed_paths:
                    break
            preflight_audit["teacher_compile_preflight"] = {
                "status": "passed" if not compile_errors else (
                    "unavailable" if any("preflight unavailable" in item for item in compile_errors) else "failed"
                ),
                "iterations": compile_history,
                "remaining_errors": compile_errors[:12],
                "scope": "Icarus compile against fixed teacher TB; no simulation",
            }

        preflight_audit_ref = self.runtime.write_json_artifact("rtl_preflight_audit.json", preflight_audit)
        manifest = {
            "files": [
                {
                    "path": path,
                    "artifact": self.runtime.write_text_artifact(
                        f"rtl_initial/{path.replace('/', '__')}", content
                    ),
                    "bytes": len(content.encode("utf-8")),
                }
                for path, content in files.items()
            ]
        }
        manifest_ref = self.runtime.write_json_artifact("rtl_manifest.json", manifest)
        self.save_context(plan_ref=plan_ref, rtl_manifest_ref=manifest_ref)
        return self.runtime.write_handoff(
            "coder",
            "tester",
            {
                "artifacts": {
                    "spec": spec_ref,
                    "plan": plan_ref,
                    "rtl_manifest": manifest_ref,
                    "preflight_audit": preflight_audit_ref,
                },
            },
            label="Coder → Tester: RTL manifest",
        )
