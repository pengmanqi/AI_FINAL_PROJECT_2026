"""Behavioral preflight helpers for the L1 cache workflow."""
from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path
from typing import Any

def _same_cycle_refill_evidence(packet: dict[str, Any]) -> bool:
    trace = packet.get("l1_fetch_trace") or {}
    if not isinstance(trace, dict): return False
    for sample in trace.get("samples") or []:
        if not isinstance(sample, dict): continue
        req = sample.get("ic_mem_req_valid_inner", sample.get("ic_mem_req_valid"))
        ready = sample.get("ic_mem_req_ready_inner", sample.get("ic_mem_req_ready"))
        resp = sample.get("ic_mem_resp_valid_inner", sample.get("ic_mem_resp_valid"))
        if str(req) == "1" and str(ready) == "1" and str(resp) == "1": return True
    return False


def repair_l1_icache_geometry_from_preflight(source: str, errors: list[str]) -> str | None:
    """Apply only exact Spec-backed 16B I-cache field fixes proven by the offset micro-test."""
    if not any("word select offset" in error or "16-byte line offset" in error for error in errors):
        return None
    import re
    updated = source
    substitutions = (
        (r"(?m)^(\s*logic\s+)\[24:0\](\s+(?:line_tag|refill_tag|req_tag|sel_tag)\b)", r"\1[23:0]\2"),
        (r"(assign\s+req_tag\s*=\s*cpu_req_addr\[)31:7(\])", r"\g<1>31:8\2"),
        (r"(assign\s+req_idx\s*=\s*cpu_req_addr\[)6:3(\])", r"\g<1>7:4\2"),
        (r"(assign\s+req_wsel\s*=\s*cpu_req_addr\[)2:1(\])", r"\g<1>3:2\2"),
        (r"(assign\s+refill_base_addr\s*=\s*\{\s*refill_tag\s*,\s*refill_idx\s*,\s*)3'b000(\s*\};)", r"\g<1>4'b0000\2"),
    )
    changed = False
    for pattern, replacement in substitutions:
        updated, count = re.subn(pattern, replacement, updated)
        changed |= count > 0
    if not changed or updated == source:
        return None
    return updated

def repair_l1_flush_epoch(files: dict[str, str]) -> tuple[dict[str, str], dict[str, Any]]:
    """Correct the known unsafe unconditional epoch-next increment from this run's RTL."""
    import re
    updated = dict(files)
    path = "rtl/hazard_unit.sv"
    source = updated.get(path, "")
    if not source or "halt_pending_q" in source:
        return updated, {"changed": False, "reason": "no supported unconditional-increment pattern"}
    pattern = re.compile(
        r"always\s*@\s*\(posedge\s+clk\)\s*begin\s*"
        r"if\s*\(!rst_n\)\s*flush_epoch\s*<=\s*2'd0;\s*"
        r"else\s+if\s*\(redirect_valid\s*\|\|\s*halt_pending\)\s*"
        r"flush_epoch\s*<=\s*flush_epoch\s*\+\s*2'd1;\s*end\s*"
        r"assign\s+flush_epoch_next\s*=\s*flush_epoch\s*\+\s*2'd1\s*;",
        re.S,
    )
    replacement = """always @(posedge clk) begin
        if (!rst_n) begin
            flush_epoch <= 2'd0;
            halt_pending_q <= 1'b0;
        end else begin
            halt_pending_q <= halt_pending;
            if (redirect_valid || (halt_pending && !halt_pending_q))
                flush_epoch <= flush_epoch + 2'd1;
        end
    end

    assign flush_epoch_next =
        (redirect_valid || (halt_pending && !halt_pending_q))
            ? (flush_epoch + 2'd1)
            : flush_epoch;"""
    changed_source, count = pattern.subn(replacement, source, count=1)
    if count != 1:
        return updated, {"changed": False, "reason": "unconditional-increment pattern not matched"}
    declaration = re.search(r"(?m)^(\s*logic\s*\[1:0\]\s*flush_epoch\s*;)", changed_source)
    if not declaration:
        return updated, {"changed": False, "reason": "flush_epoch declaration not found"}
    changed_source = changed_source[:declaration.end()] + "\n    logic halt_pending_q;" + changed_source[declaration.end():]
    updated[path] = changed_source
    return updated, {
        "changed": True,
        "file": path,
        "rule": "flush_epoch_next holds when no redirect or halt_pending rising edge; increments once per event",
    }


def repair_l1_icache_hit_latency(files: dict[str, str]) -> tuple[dict[str, str], dict[str, Any]]:
    """Register accepted I-cache hits so IF sees the response with req_pending already set."""
    path = "rtl/icache.sv"
    updated = dict(files)
    source = updated.get(path, "")
    if not source or "hit_resp_valid" in source:
        return updated, {"changed": False, "reason": "no supported combinational-hit pattern"}
    output_old = """    logic hit_resp;
    assign hit_resp = cpu_req_valid && cpu_req_ready && hit;

    assign cpu_resp_valid = hit_resp || (refill_complete && (refill_epoch == flush_epoch));

    always @* begin
        if (hit_resp)
            cpu_resp_data = hit_word;
        else if (refill_complete && (refill_epoch == flush_epoch))
            cpu_resp_data = completed_word;
        else
            cpu_resp_data = 32'd0;
    end"""
    output_new = """    logic hit_resp;
    logic hit_resp_valid;
    logic [31:0] hit_resp_data;
    assign hit_resp = cpu_req_valid && cpu_req_ready && hit;

    assign cpu_resp_valid = hit_resp_valid || (refill_complete && (refill_epoch == flush_epoch));

    always @* begin
        if (hit_resp_valid)
            cpu_resp_data = hit_resp_data;
        else if (refill_complete && (refill_epoch == flush_epoch))
            cpu_resp_data = completed_word;
        else
            cpu_resp_data = 32'd0;
    end"""
    if output_old not in source:
        return updated, {"changed": False, "reason": "combinational hit response block not matched"}
    source = source.replace(output_old, output_new, 1)
    reset_old = """            cpu_req_pending   <= 1'b0;
            cpu_req_wsel      <= 2'd0;"""
    reset_new = """            cpu_req_pending   <= 1'b0;
            hit_resp_valid    <= 1'b0;
            hit_resp_data     <= 32'd0;
            cpu_req_wsel      <= 2'd0;"""
    if reset_old not in source:
        return updated, {"changed": False, "reason": "reset insertion point not matched"}
    source = source.replace(reset_old, reset_new, 1)
    else_old = """        end else begin
            case (state)"""
    else_new = """        end else begin
            hit_resp_valid <= 1'b0;
            case (state)"""
    if else_old not in source:
        return updated, {"changed": False, "reason": "sequential default insertion point not matched"}
    source = source.replace(else_old, else_new, 1)
    hit_old = """                        if (hit) begin
                            // Hit: response this cycle, no state change needed
                            cpu_req_pending <= 1'b0;"""
    hit_new = """                        if (hit) begin
                            // Return accepted hit in the following cycle.
                            hit_resp_valid <= 1'b1;
                            hit_resp_data  <= hit_word;
                            cpu_req_pending <= 1'b0;"""
    if hit_old not in source:
        return updated, {"changed": False, "reason": "accepted hit branch not matched"}
    source = source.replace(hit_old, hit_new, 1)
    updated[path] = source
    return updated, {
        "changed": True,
        "file": path,
        "rule": "accepted I-cache hit produces a registered one-cycle response after the acceptance edge",
    }


def _l1_hazard_epoch_preflight(source: str) -> list[str]:
    """Simulate flush_epoch_next hold/increment semantics on this run's hazard_unit."""
    tb = r"""module tb_epoch;
      reg clk=0, rst_n=0, id_valid=0, ex_valid=0, ex_is_load=0;
      reg [4:0] id_rs1=0, id_rs2=0, ex_rd=0;
      reg ex_branch_taken=0, ex_is_jump=0, halt_pending=0, halted=0, mem_stall=0;
      wire load_use_stall, redirect_valid, flush_if_id, flush_id_ex, halt_freeze;
      wire [1:0] flush_epoch_next;
      always #5 clk=~clk;
      hazard_unit dut(
        .clk(clk), .rst_n(rst_n), .id_valid(id_valid), .id_rs1(id_rs1), .id_rs2(id_rs2),
        .ex_valid(ex_valid), .ex_is_load(ex_is_load), .ex_rd(ex_rd),
        .ex_branch_taken(ex_branch_taken), .ex_is_jump(ex_is_jump), .halt_pending(halt_pending),
        .halted(halted), .mem_stall(mem_stall), .load_use_stall(load_use_stall),
        .redirect_valid(redirect_valid), .flush_if_id(flush_if_id), .flush_id_ex(flush_id_ex),
        .halt_freeze(halt_freeze), .flush_epoch_next(flush_epoch_next));
      initial begin
        repeat(2) @(posedge clk); #1; rst_n=1;
        @(negedge clk); #1;
        if (flush_epoch_next !== 2'd0) $fatal(1,"epoch must hold at zero without events: %0d",flush_epoch_next);
        ex_valid=1; ex_branch_taken=1; #1;
        if (flush_epoch_next !== 2'd1) $fatal(1,"redirect must advance epoch once: %0d",flush_epoch_next);
        @(posedge clk); #1; ex_valid=0; ex_branch_taken=0;
        #1; if (flush_epoch_next !== 2'd1) $fatal(1,"epoch must hold after redirect: %0d",flush_epoch_next);
        @(negedge clk); halt_pending=1; #1;
        if (flush_epoch_next !== 2'd2) $fatal(1,"halt-pending entry must advance epoch: %0d",flush_epoch_next);
        @(posedge clk); #1; #1;
        if (flush_epoch_next !== 2'd2) $fatal(1,"sustained halt-pending must not repeatedly advance epoch: %0d",flush_epoch_next);
        @(negedge clk); halt_pending=0;
        @(posedge clk); #1;
        @(negedge clk); halt_pending=1; #1;
        if (flush_epoch_next !== 2'd3) $fatal(1,"new halt-pending entry must advance epoch: %0d",flush_epoch_next);
        $display("L1_EPOCH_PASS"); $finish;
      end
      initial begin #500; $fatal(1,"epoch preflight timeout"); end
    endmodule
"""
    with tempfile.TemporaryDirectory(prefix="agent_l1_epoch_preflight_") as temp:
        base = Path(temp); rtl = base / "hazard_unit.sv"; bench = base / "tb.sv"; exe = base / "tb.vvp"
        rtl.write_text(source, encoding="utf-8"); bench.write_text(tb, encoding="utf-8")
        try:
            result = subprocess.run(["iverilog", "-g2012", "-s", "tb_epoch", "-o", str(exe), str(rtl), str(bench)], text=True, capture_output=True, timeout=25, check=False)
        except FileNotFoundError:
            return ["L1 epoch preflight unavailable: iverilog executable not found"]
        except subprocess.TimeoutExpired:
            return ["L1 epoch preflight compile timed out"]
        if result.returncode:
            return ["L1 epoch preflight compile failed: " + (result.stderr or result.stdout or "compile failed").strip()[:1200]]
        try:
            sim = subprocess.run(["vvp", str(exe)], text=True, capture_output=True, timeout=5, check=False)
        except subprocess.TimeoutExpired:
            return ["L1 epoch preflight simulation timed out"]
        output = (sim.stdout or "") + "\n" + (sim.stderr or "")
        if sim.returncode or "L1_EPOCH_PASS" not in output:
            return ["L1 epoch semantic preflight failed: " + output.strip()[:1200]]
        return []


def _l1_icache_same_cycle_preflight(source: str) -> list[str]:
    """Exercise one-cycle memory responses coincident with every accepted refill beat."""
    tb = r"""module tb_icache_same_cycle;
      logic clk=0, rst_n=0, cpu_req_valid=0, flush=0;
      logic [31:0] cpu_req_addr=0;
      logic cpu_req_ready, cpu_resp_valid;
      logic [31:0] cpu_resp_data;
      logic [1:0] flush_epoch=0;
      logic mem_req_valid, mem_req_ready=1;
      logic [31:0] mem_req_addr;
      logic mem_resp_valid;
      logic [31:0] mem_resp_data;
      integer accepted=0, cycles=0, word_index;
      logic got_resp=0;
      logic [31:0] got_data=0, expected_word;
      always #5 clk=~clk;
      always_comb begin
        mem_resp_valid = mem_req_valid && mem_req_ready;
        case (accepted)
          0: mem_resp_data=32'h11223344;
          1: mem_resp_data=32'h55667788;
          2: mem_resp_data=32'h99aabbcc;
          default: mem_resp_data=32'hddeeff00;
        endcase
      end
      always @(posedge clk) begin
        if (!rst_n) accepted <= 0;
        else if (mem_req_valid && mem_req_ready) begin
          case (accepted)
            0: if (mem_req_addr !== 32'h00000000) $fatal(1,"refill beat 0 address %08x",mem_req_addr);
            1: if (mem_req_addr !== 32'h00000004) $fatal(1,"refill beat 1 address %08x",mem_req_addr);
            2: if (mem_req_addr !== 32'h00000008) $fatal(1,"refill beat 2 address %08x",mem_req_addr);
            3: if (mem_req_addr !== 32'h0000000c) $fatal(1,"refill beat 3 address %08x",mem_req_addr);
            default: $fatal(1,"extra refill request");
          endcase
          accepted <= accepted+1;
        end
        if (rst_n && cpu_resp_valid) begin got_resp <= 1; got_data <= cpu_resp_data; end
      end
      icache dut(.clk(clk),.rst_n(rst_n),.cpu_req_valid(cpu_req_valid),.cpu_req_addr(cpu_req_addr),
        .cpu_req_ready(cpu_req_ready),.cpu_resp_valid(cpu_resp_valid),.cpu_resp_data(cpu_resp_data),
        .flush(flush),.flush_epoch(flush_epoch),.mem_req_valid(mem_req_valid),.mem_req_ready(mem_req_ready),
        .mem_req_addr(mem_req_addr),.mem_resp_valid(mem_resp_valid),.mem_resp_data(mem_resp_data));
      initial begin
        repeat (2) @(negedge clk); rst_n=1;
        @(negedge clk); cpu_req_valid=1;
        @(negedge clk); cpu_req_valid=0; mem_req_ready=0;
        repeat (2) begin
          @(negedge clk); #1;
          if (!mem_req_valid || mem_req_addr !== 32'h00000000)
            $fatal(1,"I-cache request/address changed under backpressure: valid=%b addr=%08x",mem_req_valid,mem_req_addr);
        end
        mem_req_ready=1;
        while (!got_resp && cycles<20) begin @(negedge clk); cycles=cycles+1; end
        if (!got_resp) $fatal(1,"same-cycle refill response was lost; no CPU response");
        if (accepted != 4) $fatal(1,"expected four accepted refill beats, got %0d",accepted);
        if (got_data !== 32'h11223344) $fatal(1,"refilled requested word mismatch: %08x",got_data);
        for (word_index=0; word_index<4; word_index=word_index+1) begin
          @(negedge clk); cpu_req_addr=word_index*4; cpu_req_valid=1; #1;
          case (word_index)
            0: expected_word=32'h11223344;
            1: expected_word=32'h55667788;
            2: expected_word=32'h99aabbcc;
            default: expected_word=32'hddeeff00;
          endcase
          if (!cpu_req_ready)
            $fatal(1,"16-byte line offset %0d hit request was not accepted",word_index*4);
          if (cpu_resp_valid)
            $fatal(1,"16-byte line offset %0d hit response arrived before acceptance edge",word_index*4);
          @(posedge clk); #1;
          if (!cpu_resp_valid)
            $fatal(1,"16-byte line offset %0d hit response missing on next cycle",word_index*4);
          if (cpu_resp_data !== expected_word)
            $fatal(1,"word select offset %0d returned %08x expected %08x",word_index*4,cpu_resp_data,expected_word);
          @(negedge clk); cpu_req_valid=0;
        end
        if (accepted != 4) $fatal(1,"word-offset probes caused an unexpected refill: %0d",accepted);
        $display("L1_ICACHE_SAME_CYCLE_PASS"); $finish;
      end
      initial begin #1000; $fatal(1,"preflight timeout"); end
    endmodule
"""
    with tempfile.TemporaryDirectory(prefix="agent_l1_icache_preflight_") as temp:
        base=Path(temp); rtl=base/"icache.sv"; bench=base/"tb.sv"; exe=base/"tb.vvp"
        rtl.write_text(source,encoding="utf-8"); bench.write_text(tb,encoding="utf-8")
        result=subprocess.run(["iverilog","-g2012","-s","tb_icache_same_cycle","-o",str(exe),str(rtl),str(bench)],text=True,capture_output=True,timeout=25,check=False)
        if result.returncode:
            return ["L1 same-cycle ICache micro-test compile failed: "+(result.stderr or result.stdout or "compile failed").strip()[:1800]]
        try: sim=subprocess.run(["vvp",str(exe)],text=True,capture_output=True,timeout=5,check=False)
        except subprocess.TimeoutExpired: return ["L1 same-cycle ICache micro-test timed out"]
        output=(sim.stdout or "")+"\n"+(sim.stderr or "")
        if sim.returncode or "L1_ICACHE_SAME_CYCLE_PASS" not in output:
            return ["L1 same-cycle ICache micro-test failed: "+output.strip()[:1800]]
        return []



def repair_l1_pipeline_integration(files: dict[str, str]) -> tuple[dict[str, str], dict[str, Any]]:
    """Repair only proven current-run L1 integration patterns; never load old RTL."""
    import re
    updated = dict(files)
    actions: list[dict[str, str]] = []

    def sub(path: str, pattern: str, replacement: str, reason: str, flags: int = 0) -> bool:
        source = updated.get(path, "")
        result, count = re.subn(pattern, replacement, source, count=1, flags=flags)
        if count and result != source:
            updated[path] = result
            actions.append({"file": path, "action": reason})
            return True
        return False

    top_path, if_path = "rtl/rv32i5.sv", "rtl/if_stage.sv"
    id_path, hazard_path = "rtl/id_stage.sv", "rtl/hazard_unit.sv"
    top = updated.get(top_path, "")
    if_text = updated.get(if_path, "")
    hazard = updated.get(hazard_path, "")

    # IF/ID valid is consumed by ID on a clock edge: clear after consume, hold only on stall.
    sub(if_path,
        r"(ifid_epoch_r\s*<=\s*ifid_write_epoch\s*;\s*end)(\s*\n\s*// Fetch PC update)",
        r"\1 else if (!stall) begin\n                ifid_valid_r <= 1'b0;\n            end\2",
        "clear consumed IF/ID valid while preserving it during stall")

    if re.search(r"assign\s+redirect_pc\s*=\s*32'd0\s*;", hazard):
        sub(top_path,
            r"(if_stage\s+\w+\s*\(.*?\.redirect_pc\s*\()\s*redirect_pc\s*(\))",
            r"\1ex_redirect_pc\2",
            "route resolved EX branch target around tied-zero hazard placeholder", re.S)

    # Apply hazard flush at ID/EX; use raw IF valid at hazard input to avoid a combinational loop.
    if re.search(r"\.id_ex_flush\s*\(\s*id_ex_flush\s*\)", top):
        sub(top_path,
            r"(hazard_unit\s+\w+\s*\(.*?\.id_valid\s*\()\s*id_valid\s*(\))",
            r"\1if_id_valid\2", "feed raw IF/ID valid to hazard detector", re.S)
        sub(top_path,
            r"(id_stage\s+\w+\s*\(.*?\.if_id_valid\s*\()\s*if_id_valid\s*(\))",
            r"\1(if_id_valid && !id_ex_flush && !halt_pending && !halted)\2",
            "gate ID/EX capture on flush and halt", re.S)

    # WB exit code reads architectural x10, never the debug mux.
    if re.search(r"wb_stage\s+\w+\s*\(.*?\.arch_x10\s*\(\s*dbg_reg_data\s*\)", top, re.S):
        if "output logic [31:0] arch_x10" not in updated.get(id_path, ""):
            sub(id_path, r"(output\s+logic\s+\[31:0\]\s+dbg_reg_data\s*,)",
                r"\1\n    output logic [31:0] arch_x10,", "expose architectural x10")
        if "assign arch_x10 = regs[10];" not in updated.get(id_path, ""):
            sub(id_path, r"(assign\s+dbg_reg_data\s*=\s*[^;]+;)",
                r"\1\n    assign arch_x10 = regs[10];", "drive architectural x10")
        sub(top_path, r"(logic\s+\[1:0\]\s+flush_epoch\s*;)",
            r"\1\n    logic [31:0] arch_x10;", "declare architectural x10 net")
        sub(top_path,
            r"(id_stage\s+\w+\s*\(.*?\.dbg_reg_data\s*\(\s*dbg_reg_data\s*\)\s*,)",
            r"\1\n        .arch_x10          (arch_x10),", "connect architectural x10", re.S)
        sub(top_path,
            r"(wb_stage\s+\w+\s*\(.*?\.arch_x10\s*\()\s*dbg_reg_data\s*(\))",
            r"\1arch_x10\2", "connect WB to architectural x10", re.S)

    # Register debug reads originate at the architectural register file in ID.
    # A WB-stage debug output is commonly an unrelated or undriven net.
    sub(top_path,
        r"(assign\s+dbg_reg_data\s*=\s*)wb_dbg_reg_data(\s*;)",
        r"\1id_dbg_reg_data\2", "route architectural debug reads from ID register file")

    # Some generated plans duplicate the debug output in WB and incorrectly use
    # that output as the ECALL exit code. Keep the public debug contract, but
    # source both architectural debug reads and x10 from the ID register file.
    top = updated.get(top_path, "")
    wb_text = updated.get("rtl/wb_stage.sv", "")
    if re.search(r"wb_stage\s+\w+\s*\(.*?\.dbg_reg_data\s*\(\s*wb_dbg_reg_data\s*\)", top, re.S):
        if "output logic [31:0] arch_x10" not in updated.get(id_path, ""):
            sub(id_path, r"(output\s+logic\s+\[31:0\]\s+dbg_reg_data\s*,)",
                r"\1\n    output logic [31:0] arch_x10,", "expose architectural x10 separately from debug mux")
        id_source = updated.get(id_path, "")
        id_code = re.sub(r"/\*.*?\*/|//[^\n]*", "", id_source, flags=re.S)
        if not re.search(r"\barch_x10\s*(?:<=|=)", id_code):
            inserted = sub(id_path, r"(assign\s+dbg_reg_data\s*=\s*[^;]+;)",
                           r"\1\n    assign arch_x10 = regs[10];", "drive architectural x10 directly from register file")
            if not inserted:
                sub(id_path,
                    r"(always\s+@\*\s+begin\s*\n\s*dbg_reg_data\s*=.*?\n\s*end)",
                    r"\1\n    assign arch_x10 = regs[10];",
                    "drive architectural x10 beside combinational debug mux", re.S)
        top = updated.get(top_path, "")
        if not re.search(r"logic\s+\[31:0\]\s+id_arch_x10\s*;", top):
            sub(top_path, r"(logic\s+\[31:0\]\s+id_dbg_reg_data\s*;)",
                r"\1\n    logic [31:0] id_arch_x10;", "declare architectural x10 net")
        top = updated.get(top_path, "")
        id_instance = re.search(r"id_stage\s+\w+\s*\(.*?\);", top, re.S)
        if id_instance and ".arch_x10" not in id_instance.group(0):
            sub(top_path,
                r"(id_stage\s+\w+\s*\(.*?\.dbg_reg_data\s*\(\s*id_dbg_reg_data\s*\)\s*,)",
                r"\1\n        .arch_x10       (id_arch_x10),", "connect ID register-file x10", re.S)
        if not re.search(r"input\s+logic\s+\[31:0\]\s+arch_x10", wb_text):
            sub("rtl/wb_stage.sv",
                r"(input\s+logic\s+\[4:0\]\s+dbg_reg_addr\s*,)",
                r"\1\n    input  logic [31:0] arch_x10,", "add dedicated architectural x10 input to WB")
        sub("rtl/wb_stage.sv", r"(exit_code\s*<=\s*)dbg_reg_data(\s*;)",
            r"\1arch_x10\2", "sample architectural x10 for ECALL exit code")
        sub(top_path,
            r"(wb_stage\s+\w+\s*\(.*?\.dbg_reg_data\s*\()\s*wb_dbg_reg_data\s*(\))",
            r"\1\2", "disconnect unused WB debug output", re.S)
        top = updated.get(top_path, "")
        wb_instance = re.search(r"wb_stage\s+\w+\s*\(.*?\);", top, re.S)
        if wb_instance and ".arch_x10" not in wb_instance.group(0):
            sub(top_path,
                r"(wb_stage\s+\w+\s*\(.*?\.dbg_reg_data\s*\(\s*\)\s*,)",
                r"\1\n        .arch_x10         (id_arch_x10),", "connect WB ECALL x10 from ID register file", re.S)
        sub(top_path,
            r"(assign\s+dbg_reg_data\s*=\s*)wb_dbg_reg_data(\s*;)",
            r"\1id_dbg_reg_data\2", "route debug reads from ID register file")

    # If ID directly drives the public top-level debug output while the top also
    # assigns that output, route ID through one private net and keep one driver.
    top = updated.get(top_path, "")
    if re.search(r"id_stage\s+\w+\s*\(.*?\.dbg_reg_data\s*\(\s*dbg_reg_data\s*\)", top, re.S):
        if not re.search(r"logic\s+\[31:0\]\s+id_dbg_reg_data\s*;", top):
            sub(top_path, r"(logic\s+\[31:0\]\s+id_pc\s*;)",
                r"\1\n    logic [31:0] id_dbg_reg_data;", "declare private ID debug-read net")
        sub(top_path,
            r"(id_stage\s+\w+\s*\(.*?\.dbg_reg_data\s*\()\s*dbg_reg_data\s*(\))",
            r"\1id_dbg_reg_data\2", "remove ID module driver from public debug output", re.S)
        top = updated.get(top_path, "")
        if re.search(r"assign\s+dbg_reg_data\s*=", top):
            sub(top_path, r"assign\s+dbg_reg_data\s*=\s*[^;]+;",
                "assign dbg_reg_data = id_dbg_reg_data;", "keep a single architectural debug-output driver")
        else:
            sub(top_path, r"\bendmodule\s*$",
                "assign dbg_reg_data = id_dbg_reg_data;\nendmodule", "drive public debug output from ID register file")
    top = updated.get(top_path, "")

    # Do not collapse younger EX/MEM and older MEM/WB forwarding values.
    sub(top_path,
        r"(ex_stage\s+\w+\s*\(.*?\.fwd_exmem_data\s*\()\s*memwb_wb_data\s*(\))",
        r"\1ex_mem_alu_result\2", "wire EX/MEM forwarding from current result", re.S)

    findings: list[dict[str, str]] = []
    if_text = updated.get(if_path, "")
    if re.search(r"ifid_valid_r\s*<=\s*1'b1", if_text) and not re.search(
        r"else\s+if\s*\(\s*!stall\s*\)\s*begin\s*ifid_valid_r\s*<=\s*1'b0", if_text
    ):
        findings.append({"rule": "ifid_single_consume", "files": if_path,
                         "evidence": "IF/ID valid is set by a response but no clear-on-consume branch was found."})
    top = updated.get(top_path, "")
    if re.search(r"assign\s+redirect_pc\s*=\s*32'd0\s*;", updated.get(hazard_path, "")) and re.search(
        r"if_stage\s+\w+\s*\(.*?\.redirect_pc\s*\(\s*redirect_pc\s*\)", top, re.S
    ):
        findings.append({"rule": "redirect_target", "files": f"{top_path}, {hazard_path}",
                         "evidence": "IF uses a hazard redirect output tied to 32'd0 instead of EX's resolved target."})
    id_text = updated.get(id_path, "")
    id_code = re.sub(r"/\*.*?\*/|//[^\n]*", "", id_text, flags=re.S)
    if re.search(r"\boutput\b[^,;]*\barch_x10\b", id_code) and not re.search(r"\barch_x10\s*(?:<=|=)", id_code):
        findings.append({"rule": "architectural_x10_undriven", "files": id_path,
                         "evidence": "ID exposes architectural x10 but has no procedural or continuous assignment to it."})
    if re.search(r"id_stage\s+\w+\s*\(.*?\.dbg_reg_data\s*\(\s*dbg_reg_data\s*\)", top, re.S):
        findings.append({"rule": "debug_output_multi_driver", "files": top_path,
                         "evidence": "ID debug output still directly drives the public top-level port."})
    if len(re.findall(r"assign\s+dbg_reg_data\s*=", top)) > 1:
        findings.append({"rule": "debug_output_multiple_assigns", "files": top_path,
                         "evidence": "Top-level debug output has multiple continuous assignments."})
    if re.search(r"assign\s+dbg_reg_data\s*=\s*wb_dbg_reg_data\s*;", top):
        findings.append({"rule": "debug_reads_wrong_stage", "files": top_path,
                         "evidence": "Top-level debug register read is routed from WB output instead of the ID register file."})
    id_inst = re.search(r"id_stage\s+\w+\s*\(.*?\);", top, re.S)
    if re.search(r"\.id_ex_flush\s*\(\s*id_ex_flush\s*\)", top) and (not id_inst or "!id_ex_flush" not in id_inst.group(0)):
        findings.append({"rule": "idex_flush_unused", "files": top_path,
                         "evidence": "Top connects id_ex_flush to hazard but does not gate ID-stage valid."})
    if re.search(r"wb_stage\s+\w+\s*\(.*?\.arch_x10\s*\(\s*dbg_reg_data\s*\)", top, re.S):
        findings.append({"rule": "exit_code_debug_mux", "files": f"{top_path}, {id_path}, rtl/wb_stage.sv",
                         "evidence": "WB x10 is driven from the debug-address mux."})
    if re.search(r"\.fwd_exmem_data\s*\(\s*memwb_wb_data\s*\)", top) and re.search(
        r"\.fwd_memwb_data\s*\(\s*memwb_wb_data\s*\)", top
    ):
        findings.append({"rule": "forwarding_paths_collapsed", "files": top_path,
                         "evidence": "EX/MEM and MEM/WB forwarding both use the same MEM/WB net."})
    return updated, {"schema_version": 1, "kind": "run_local_l1_pipeline_integration_audit",
                     "scope": "current generated RTL only; no historical RTL loaded or reused",
                     "repairs": actions, "findings": findings,
                     "note": "Static findings are not a functional pass; fixed Teacher TB remains authoritative."}
