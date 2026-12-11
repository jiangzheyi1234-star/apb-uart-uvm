#!/usr/bin/env python3
"""Publish equivalent serial/parallel UART runs from two actual measured reports."""

from __future__ import annotations

import argparse
from hashlib import file_digest
import json
import math
from pathlib import Path
import re
import shutil

from build_evidence import read_json, reference, validate_transcript


def check(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def read_artifact(filename: str, report: Path) -> Path:
    path = reference(filename, report, report.parent)
    check(path.is_relative_to(report.parent) and path.stat().st_size > 0,
          f"Artifact must be a nonempty file in its own result directory: {path}")
    return path


def run_matrix(report: dict) -> dict[tuple[str, int], dict]:
    rows = report["runs"]
    matrix = {(row["test"], row["seed"]): row for row in rows}
    check(report["suite"] == "uart" and report["rtl_variant"] == "fixed"
          and report["simulator"] == "verilator" and report["status"] == "PASS"
          and report["coverage"]["status"] == "EXPORTED", "Expected actual fixed UART PASS with coverage")
    check(len(matrix) == len(rows) and all(row["status"] == "PASS" for row in rows),
          "Expected unique passing test and seed identities")
    check(all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", test) and type(seed) is int and seed > 0
              for test, seed in matrix), "Invalid test class or seed identity")
    coverage_inputs = report["coverage"]["inputs"]
    check(len(coverage_inputs) == len(rows) and set(coverage_inputs) == {row["coverage_file"] for row in rows},
          "Merged coverage inputs must include each recorded coverage file exactly once")
    return matrix


def phase_summary(report: dict, timing: dict, label: str) -> dict:
    wall = timing["wall_seconds"]
    job_count = report.get("run_jobs", 1)
    check(timing["returncode"] == 0 and math.isfinite(wall) and wall > 0, "Missing completed wall-clock measurement")
    phases = {"build_seconds": report["build"], "coverage_tool_seconds": report["coverage"]["commands"]}
    result = {"label": label, "run_jobs": job_count, "wall_seconds": wall}
    for name, commands in phases.items():
        check(bool(commands) and all(command["returncode"] == 0 and not command["timed_out"]
              and math.isfinite(command["elapsed_seconds"]) and command["elapsed_seconds"] >= 0 for command in commands),
              f"Missing successful process timing: {name}")
        result[name] = round(sum(command["elapsed_seconds"] for command in commands), 3)
    check(wall >= result["build_seconds"] + result["coverage_tool_seconds"], "Phase durations exceed total wall time")
    return result


def comparable_command(row: dict) -> list[str]:
    paths = ((row["coverage_file"], "<coverage>"), (row["waveform_file"], "<waveform>"))
    command = row["command"]
    check(all(path and any(argument.endswith(path) for argument in command) for path, _ in paths),
          "Simulation command must capture its reported coverage and waveform")
    for path, placeholder in paths:
        command = [argument.replace(path, placeholder) for argument in command]
    return command


def build(before_path: Path, after_path: Path, before_timing: Path, after_timing: Path, out: Path) -> int:
    paths = (before_path, after_path)
    before, after = reports = [read_json(path) for path in paths]
    for key in ("tool_version", "planned_build_commands", "compiled_binary"):
        check(before[key] == after[key], f"Benchmark configurations are different: {key}")
    snapshots = [report["source_manifest"] for report in reports]
    for key in ("snapshot_sha256", "project_files", "uvm_files"):
        check(snapshots[0][key] == snapshots[1][key], f"Compiled source snapshots are different: {key}")
    for key in ("code_summary", "functional_bins"):
        check(before["coverage"][key] == after["coverage"][key], f"Coverage summaries differ: {key}")
    baseline, accelerated = [run_matrix(report) for report in reports]
    check(list(baseline) == list(accelerated), "The ordered test/seed plans differ")
    check(bool(baseline), "Missing simulation results")
    phases = [phase_summary(report, read_json(timing), label) for report, timing, label in zip(
        reports, (before_timing, after_timing), ("原串行流程", "三路并行与单次覆盖合并"), strict=True)]
    check([phase["run_jobs"] for phase in phases] == [1, 3], "Expected one and three simulation workers")

    files = {}
    audit = []
    cases = []
    for identity, first in baseline.items():
        second = accelerated[identity]
        check(comparable_command(first) == comparable_command(second), f"Simulator commands differ: {identity}")
        test, seed = identity
        directory = f"{test}_seed_{seed}"
        pair = {"test": test, "seed": seed}
        fingerprints = {"test": test, "seed": seed}
        for side, run, path in zip(("before", "after"), (first, second), paths, strict=True):
            log, vcd, coverage = (read_artifact(run[key], path) for key in ("log", "waveform_file", "coverage_file"))
            check(all(artifact.parent == path.parent / directory for artifact in (log, vcd, coverage)),
                  f"Artifact names do not resolve to {directory}")
            validate_transcript(run, log.read_text(encoding="utf-8", errors="replace"))
            pair[side] = {"status": run["status"], "elapsed_seconds": run["elapsed_seconds"],
                          "log": f"{side}/{directory}/simulation.log", "vcd": f"{side}/{directory}/waves.vcd"}
            files[pair[side]["log"]] = log
            files[pair[side]["vcd"]] = vcd
            fingerprints[side] = {"coverage_dat_sha256": digest(coverage), "vcd_sha256": digest(vcd)}
        check(fingerprints["before"] == fingerprints["after"], f"Raw artifacts differ: {identity}")
        cases.append(pair)
        audit.append(fingerprints)

    merged = {}
    for key in ("merged_database", "lcov"):
        originals = [read_artifact(report["coverage"][key], path) for report, path in zip(reports, paths, strict=True)]
        fingerprints = [digest(path) for path in originals]
        check(fingerprints[0] == fingerprints[1], f"Merged artifacts differ: {key}")
        name = f"coverage/{originals[0].name}"
        files[name] = originals[0]
        merged[key] = {"url": name, "before_sha256": fingerprints[0], "after_sha256": fingerprints[1]}

    for side, phase, raw, timing in zip(("before", "after"), phases, paths, (before_timing, after_timing), strict=True):
        phase["raw_report"] = f"{side}/report.json"
        phase["timing_log"] = f"{side}/timing.json"
        files[phase["raw_report"]] = raw
        files[phase["timing_log"]] = timing

    count = len(cases)
    report = {"schema_version": 1, "testcase_count": count, "tool_version": before["tool_version"],
              "compiled_binary_sha256": before["compiled_binary"]["sha256"],
              "source_snapshot_sha256": snapshots[0]["snapshot_sha256"], "before": phases[0], "after": phases[1],
              "consistency": {"runs": count, "raw_coverage_matches": count, "raw_vcd_matches": count,
                              "merged_database_match": True, "lcov_match": True},
              "cases": cases, "equivalence_url": "equivalence.json"}

    out.mkdir(parents=True, exist_ok=False)
    for name, source in files.items():
        target = out / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    for name, value in (("equivalence.json", {"matrix": audit, "merged": merged}), ("report.json", report)):
        (out / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    manifest = [{"bundled_path": path.relative_to(out).as_posix(), "bytes": path.stat().st_size, "sha256": digest(path)}
                for path in sorted(out.rglob("*")) if path.is_file()]
    (out / "inputs.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ("before", "after", "before-timing", "after-timing", "out"):
        parser.add_argument("--" + option, required=True, type=Path)
    args = parser.parse_args()
    try:
        count = build(*(getattr(args, name).resolve() for name in ("before", "after", "before_timing", "after_timing", "out")))
    except (ValueError, OSError, KeyError) as error:
        parser.exit(2, f"PERFORMANCE_EVIDENCE_ERROR: {error}\n")
    print(f"PERFORMANCE_EVIDENCE_BUILT: {count} equivalent pairs")


if __name__ == "__main__":
    main()
