#!/usr/bin/env python3
"""Prove receive FIFO ordering through the actual UART APB read decoder."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor


ROOT = Path(__file__).resolve().parents[2]
SOURCES = (
    "rtl_fixed/apb_uart.sv",
    "rtl_fixed/io_generic_fifo.sv",
    "rtl_fixed/uart_tx.sv",
    "rtl_fixed/uart_interrupt.sv",
    "flow/formal/rx_source_abstract.sv",
    "flow/formal/apb_uart_rx_order_formal.sv",
    "flow/formal/run_rx_fifo.py",
)
ASSUMPTIONS = (
    "One initializing common reset; properties apply after reset release.",
    "Legal read-only APB traffic may be idle or back-to-back. All address aliases are allowed. DLAB remains zero; no FIFO clears.",
    "The UART decoder is abstracted as an arbitrary byte/flags producer obeying ready/valid hold. The APB decoder and depth-16 RX FIFO are actual RTL.",
    "Ordering covers only accepted bytes. Exactly once is conditional on enough completed software reads; no fairness or eventual read is assumed.",
    "The low byte of an empty RBR read is unspecified; it consumes no accepted byte.",
)
PROPERTY = "Every completed nonempty RBR read retires exactly one accepted byte in order, with no underflow, overwrite, duplication or loss."
OBSERVATIONS = {
    "rx_valid": "rx_valid",
    "rx_ready": "rx_ready",
    "rx_data": "frame_data",
    "parity_error": "parity",
    "framing_error": "framing",
    "fifo_rx_valid": "fifo_valid",
    "fifo_rx_ready": "fifo_read",
    "regs_q": "registers",
    "rx_elements": "count",
    "uart_rx_fifo_i.pointer_out": "head",
    "uart_rx_fifo_i.pointer_in": "tail",
    **{f"uart_rx_fifo_i.buffer[{slot}]": f"slot_{slot}" for slot in range(16)},
}
COVERS = (
    ("concurrent", "COVER_CONCURRENT", "At least two pending bytes and a real new byte accepted on the same cycle as a nonempty RBR read; the new byte differs from the retired byte."),
    ("full_recovery", "COVER_FULL_RECOVERY", "A pending RX offer is blocked at full while software pops, then accepted after the slot opens."),
    ("distinct_order", "COVER_DISTINCT_ORDER", "RBR reads two different bytes, first at occupancy two and then at occupancy one."),
    ("empty_read", "COVER_EMPTY_READ", "A simultaneous empty RBR read and RX acceptance does not retire the new byte; a later nonempty RBR read retires it."),
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def lower_register_array(source: str) -> str:
    """Lower just the one packed byte array that Yosys 0.33 cannot parse."""
    declaration = r"logic\s+\[9:0\]\[7:0\]\s+regs_q, regs_n;"
    # Byte zero of this shadow vector has no indexed reader or writer. RBR
    # data comes from the FIFO. Removing the unused byte also avoids an
    # async2sync self-loop for Yosys's representation of its unreset bits.
    lowered, count = re.subn(declaration, "logic [79:8] regs_q, regs_n;", source)
    if count != 1:
        raise ValueError("Unexpected APB register-array declaration")
    addresses = {name: int(address, 16) for name, address in
                 re.findall(r"\b([A-Z]+)\s*=\s*3'h([0-7])\b", source)}
    if addresses.get("LCR") != 3:
        raise ValueError("The DLAB observation expects LCR at byte three")
    selection = r"\b(regs_[qn])\[([^\]\n]+)\](?:\[([0-7])(?::([0-7]))?\])?"

    def packed_slice(match: re.Match[str]) -> str:
        name, byte, high, low = match.groups()
        index = re.fullmatch(r"([A-Z]+)( \+ 'd8)?", byte)
        if not index or index[1] not in addresses or addresses[index[1]] + (8 if index[2] else 0) == 0:
            raise ValueError(f"Unsupported packed array index: {match.group()}")
        if high is None:
            offset, width = 0, 8
        elif low is None:
            offset, width = int(high), 1
        else:
            offset, width = int(low), int(high) - int(low) + 1
        if width <= 0:
            raise ValueError(f"Unsupported packed array selection: {match.group()}")
        if width == 1:
            return f"{name}[({byte}) * 8 + {offset}]"
        return f"{name}[({byte}) * 8 + {offset} +: {width}]"

    result = re.sub(selection, packed_slice, lowered)
    if re.search(r"\bregs_[qn]\[[^\]\n]+\]\s*\[", result):
        raise ValueError("A packed byte selection was not lowered")
    return result


def execute(command: list[str], out: Path, log: str, timeout: int) -> int:
    with (out / log).open("wb") as stream:
        try:
            return subprocess.run(command, cwd=out, stdout=stream, stderr=subprocess.STDOUT,
                                  timeout=timeout, check=False).returncode
        except subprocess.TimeoutExpired:
            stream.write(b"\nFormal run exceeded its timeout.\n")
            return 124


def prepare(out: Path, model: str, define: str, timeout: int) -> dict:
    steps = [
        "read_verilog -formal -sv inputs/rx_source_abstract.sv inputs/apb_uart_yosys.sv "
        "inputs/io_generic_fifo.sv inputs/uart_tx.sv inputs/uart_interrupt.sv",
        "hierarchy -check -top apb_uart_sv",
        "proc",
        "flatten",
        "memory_map",
        "cd apb_uart_sv",
        *(f"rename -output {source} proof_{name}" for source, name in OBSERVATIONS.items()),
        "cd ..",
        "rename apb_uart_sv apb_uart_rx_formal_dut",
        f"read_verilog -formal -sv {define} inputs/apb_uart_rx_order_formal.sv",
        "prep -flatten -top apb_uart_rx_order_formal",
        "async2sync",
        "opt",
        "memory_map",
        "check -assert",
        "dffunmap",
        f"write_smt2 -wires {model}.smt2",
    ]
    script, log = f"{model}.ys", f"{model}.yosys.log"
    (out / script).write_text("\n".join(steps) + "\n", encoding="ascii")
    command = ["yosys", "-Q", "-T", "-s", script]
    code = execute(command, out, log, timeout)
    info = {"command": command, "script_url": script, "log_url": log, "returncode": code}
    if code != 0:
        raise RuntimeError(f"Yosys model preparation failed: {out / log}")
    info["model_url"] = f"{model}.smt2"
    info["model_sha256"] = sha256(out / info["model_url"])
    return info


def solve(out: Path, identifier: str, mode: str, depth: int, prep: dict,
          description: str, timeout: int) -> dict:
    option = {"bmc": [], "induction": ["-i"], "cover": ["-c"]}[mode]
    witness, log = f"{identifier}.vcd", f"{identifier}.log"
    command = ["yosys-smtbmc", "-s", "z3", "--unroll", "--presat", "--noprogress", *option,
               "-t", str(depth), "--dump-vcd", witness, prep["model_url"]]
    code = execute(command, out, log, timeout)
    transcript = (out / log).read_text(encoding="utf-8")
    if code == 0 and "Status: PASSED" in transcript:
        status = "PASS"
    elif "Status: FAILED" in transcript:
        status = "FAIL"
    else:
        status = "ERROR"
    result = {"id": identifier, "mode": mode, "depth": depth, "property": description,
              "status": status, "command": command, "log_url": log, "returncode": code,
              "preparation": prep}
    if (out / witness).is_file():
        result["witness_url"] = witness
    if mode == "cover" and status == "PASS" and "witness_url" not in result:
        result["status"] = "ERROR"
    step = re.search(r"Reached cover statement[^\n]*?\bin step (\d+)", transcript)
    if step:
        result["witness_step"] = int(step.group(1))
    print(f"{identifier}: {result['status']}", flush=True)
    return result


def run_cover(out: Path, cover: tuple[str, str, str], depth: int, timeout: int) -> dict:
    identifier, define, statement = cover
    prep = prepare(out, identifier, "-D " + define, timeout)
    return solve(out, identifier, "cover", depth, prep, statement, timeout)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="new result directory")
    parser.add_argument("--bmc-depth", type=int, default=8)
    parser.add_argument("--induction-depth", type=int, default=4)
    parser.add_argument("--cover-depth", type=int, default=24)
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=150, help="seconds per subprocess")
    args = parser.parse_args()
    if (not args.bmc_depth >= args.induction_depth > 0 or args.cover_depth < 1 or
            args.timeout < 1 or args.jobs < 1):
        parser.error("Require BMC depth >= induction depth > 0 and positive cover depth, job count and timeout")

    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    inputs = out / "inputs"
    inputs.mkdir()
    sources = []
    for relative in SOURCES:
        original = ROOT / relative
        archived = inputs / original.name
        shutil.copyfile(original, archived)
        sources.append({"path": relative, "archive_url": "inputs/" + original.name, "sha256": sha256(archived)})
    lowered = inputs / "apb_uart_yosys.sv"
    lowered.write_text(lower_register_array((inputs / "apb_uart.sv").read_text(encoding="utf-8")),
                       encoding="utf-8", newline="\n")
    versions = {}
    for tool, argv in (("yosys", ["yosys", "-V"]), ("z3", ["z3", "--version"])):
        versions[tool] = subprocess.check_output(argv, text=True, timeout=10).strip()
    smtbmc = Path(shutil.which("yosys-smtbmc") or "yosys-smtbmc").resolve()
    versions["yosys-smtbmc"] = {"path": str(smtbmc), "sha256": sha256(smtbmc)}
    prepared = prepare(out, "rx_order", "", args.timeout)

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        base = pool.submit(solve, out, "base", "bmc", args.bmc_depth, prepared, PROPERTY, args.timeout)
        induction = pool.submit(solve, out, "induction", "induction", args.induction_depth, prepared,
                                PROPERTY, args.timeout)
        covers = [pool.submit(run_cover, out, cover, args.cover_depth, args.timeout) for cover in COVERS]
        results = [base.result(), induction.result(), *(future.result() for future in covers)]

    results[1]["base_run_id"] = "base"
    unbounded = (results[0]["status"] == results[1]["status"] == "PASS" and
                 "Temporal induction successful" in (out / results[1]["log_url"]).read_text(encoding="utf-8"))
    report = {"name": "APB UART RX accepted-byte ordering", "scope": PROPERTY,
              "assumptions": ASSUMPTIONS, "tools": versions, "sources": sources,
              "lowered_source": {"url": "inputs/apb_uart_yosys.sv", "sha256": sha256(lowered),
                                 "method": "Flatten the 10 x 8 packed register vector into indexed byte slices and remove its inaccessible byte zero. RBR still reads the actual FIFO."},
              "unbounded_proof": {"passed": unbounded, "base_run_id": "base", "induction_run_id": "induction"},
              "runs": results}
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
    if not unbounded or any(row["status"] != "PASS" for row in results):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
