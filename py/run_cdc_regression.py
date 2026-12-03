#!/usr/bin/env python3
"""Compile and exercise the APB CDC subsystem across distinct clock ratios."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys

from run_linux_regression import digest


ROOT = Path(__file__).resolve().parents[1]
FILELIST = ROOT / "sim/files_cdc.f"
CLOCKS_NS = (
    ("source_fast", 3, 11, 2),
    ("target_fast", 11, 3, 1),
    ("close_rates", 5, 7, 3),
    ("equal_rates_phase_shift", 5, 5, 2),
)


def run_logged(command: list[str], cwd: Path, log: Path) -> int:
    with log.open("wb") as stream:
        try:
            return subprocess.run(command, cwd=cwd, stdout=stream, stderr=subprocess.STDOUT,
                                  timeout=60, check=False).returncode
        except subprocess.TimeoutExpired:
            stream.write(b"\nTimed out after 60 seconds.\n")
            return 124


def run(out: Path, trace: bool) -> int:
    out.mkdir(parents=True, exist_ok=False)
    inputs = [FILELIST.relative_to(ROOT).as_posix(), *FILELIST.read_text(encoding="ascii").splitlines()]
    source_hashes = {name: digest(ROOT / name) for name in inputs}
    version = subprocess.run(["iverilog", "-V"], capture_output=True, text=True, check=True,
                             timeout=10).stdout.splitlines()[0]
    executable = out / "simulation.vvp"
    build = ["iverilog", "-g2012", "-s", "tb_apb_peripheral_cdc", "-o", str(executable),
             "-f", FILELIST.relative_to(ROOT).as_posix()]
    if run_logged(build, ROOT, out / "compile.log") != 0:
        raise ValueError(f"Compilation failed. See {out / 'compile.log'}")

    runs = []
    for name, source, target, phase in CLOCKS_NS:
        folder = out / name
        folder.mkdir()
        log = folder / "simulation.log"
        args = [f"+SRC_HALF_NS={source}", f"+DST_HALF_NS={target}", f"+PHASE_NS={phase}"]
        if trace:
            args.append("+TRACE=waves.vcd")
        code = run_logged(["vvp", str(executable), *args], folder, log)
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        markers = [line for line in lines if line.split(maxsplit=1)[:1] == ["APB_CDC_TEST_PASS"]]
        waves = folder / "waves.vcd"
        passed = code == 0 and len(markers) == 1 and (not trace or (waves.is_file() and waves.stat().st_size > 0))
        row = {"case": name, "source_period_ns": 2 * source, "target_period_ns": 2 * target,
               "target_start_offset_ns": phase, "returncode": code, "status": "PASS" if passed else "FAIL",
               "log": log.relative_to(out).as_posix(), "pass_detail": markers[0] if passed else None}
        if trace and waves.is_file():
            row["waveform"] = waves.relative_to(out).as_posix()
        runs.append(row)
        print(f"{name}: {row['status']} ({2 * source} ns / {2 * target} ns, offset {phase} ns)")

    passed_runs = sum(row["status"] == "PASS" for row in runs)
    if source_hashes != {name: digest(ROOT / name) for name in inputs}:
        raise ValueError("A compile input changed during the regression")
    report = {"simulator": version, "compile_log": "compile.log",
              "inputs": source_hashes,
              "passed": passed_runs, "total": len(runs), "runs": runs}
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"APB CDC {passed_runs}/{len(runs)} PASS. Evidence: {out / 'report.json'}")
    return int(passed_runs != len(runs))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True, help="fresh output directory")
    parser.add_argument("--trace", action="store_true", help="retain a VCD for every clock configuration")
    args = parser.parse_args()
    try:
        return run(args.out.resolve(), args.trace)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"APB CDC regression: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
