#!/usr/bin/env python3
"""Build an offline diagnostic workbench from audited, hash-checked evidence.

No regression result is generated here. Raw logs, measured native coverage and
VCD samples supply the data. UART, APB qualification and fault controls retain
separate scopes and denominators.
"""

from __future__ import annotations

import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import datetime, timezone
import hashlib
from html import escape
import json
import math
from pathlib import Path
import re
import shutil
import sys

from build_evidence import read_json, validate_transcript
from cdc_evidence import cdc_data
from frontend_evidence import frontend_data
from hold_evidence import hold_data
from report_coverage import native_summary, parse_records, lcov_summary, lcov_file_details, source_scope
from recovered_waveforms import recovered_wave_links
from reproduced_waveforms import reproduction_evidence
from run_regression import SUITE_PASS_MARKERS, classify_log
from waveform_data import waveform


ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = {
    "uart_parity_requirement_test", "uart_framing_requirement_test",
    "uart_error_association_test", "uart_irq_requirement_test",
}
RX_AUGMENTATION_TESTS = frozenset({"uart_rx_glitch_test", "uart_rx_overload_test"})
RX_AUGMENTATION_SUITE = "uart_rx_augmentation"
RX_STRESS_TESTS = frozenset({"uart_rx_phase_sweep_test", "uart_rx_concurrent_overload_test"})
RX_STRESS_SUITE = "uart_rx_stress"
RX_TOLERANCE_TESTS = frozenset({"uart_rx_baud_tolerance_test"})
RX_TOLERANCE_SUITE = "uart_rx_tolerance"
ERROR_IDS = re.compile(r"^\s*(?:#\s*)?UVM_ERROR\b(?!\s*:)[^\r\n]*?\[([^]\r\n]+)\]", re.MULTILINE)
FAILURE_RECORD = re.compile(r"^\s*(?:#\s*)?UVM_(?:ERROR|FATAL)\b(?!\s*:)")


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def inside(base: Path, relative: str) -> Path:
    require(isinstance(relative, str) and bool(relative), "A bundled evidence path is required")
    path = (base / relative).resolve()
    require(path.is_relative_to(base.resolve()) and path.is_file(), f"Evidence path is missing or escapes its bundle: {relative}")
    return path


def href(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root.resolve()).as_posix()


def verify_bundle(base: Path, root: Path) -> list[dict]:
    manifest = json.loads((base / "inputs.json").read_text(encoding="utf-8"))
    require(isinstance(manifest, list), f"Expected a list manifest: {base}")
    results = []
    seen = set()
    for entry in manifest:
        if not entry.get("bundled_path"):
            continue
        path = inside(base, entry["bundled_path"])
        require(path not in seen, f"Duplicate bundled input: {path}")
        seen.add(path)
        require(digest(path) == entry["sha256"] and path.stat().st_size == entry["bytes"], f"Bundled input digest/size mismatch: {path}")
        results.append({"path": href(path, root), "sha256": entry["sha256"], "bytes": entry["bytes"]})
    require(bool(results), f"Empty evidence manifest: {base}")
    return results


def relative_rtl_source(filename: str, variant: str) -> str | None:
    """Normalize only repository-relative RTL names, never an absolute suffix."""
    if not isinstance(filename, str):
        return None
    path = filename.replace("\\", "/")
    if path.startswith("/") or ":" in path:
        return None
    parts = path.split("/")
    if any(part in ("", "..") for part in parts):
        return None
    normalized = "/".join(part for part in parts if part != ".")
    folder = "rtl_fixed" if variant == "fixed" else "rtl" if variant == "upstream" else None
    return normalized if folder and re.fullmatch(rf"{folder}/[A-Za-z0-9_./-]+\.sv", normalized) else None


def coverage_code_files(base: Path, report: dict, lcov_path: Path, summary: dict) -> list[dict] | None:
    """Link only a complete RTL scope authorized by its archived source snapshot.

    Older evidence without a snapshot, absolute/untrusted SF names, or ambiguous
    aliases retains its original summary and simply has no optional drilldown.
    """
    manifest = report.get("build_source_snapshot", {}).get("manifest_input")
    if not manifest:
        return None
    snapshot = read_json(inside(base, manifest))
    variant = report["rtl_variant"]
    authorized = {relative_rtl_source(item.get("path"), variant)
                  for item in snapshot.get("project_files", []) if isinstance(item, dict)} - {None}
    selected = []
    seen = set()
    for item in lcov_file_details(lcov_path, summary):
        if source_scope(item["filename"]) != "rtl":
            continue
        source = relative_rtl_source(item["filename"], variant)
        if source is None or source not in authorized or source in seen:
            return None
        seen.add(source)
        selected.append({"source_path": source, "lines": item["lines"],
                         "branches": item["branches"], "gaps": item["gaps"]})
    scope = summary["source_scopes"].get("rtl", {})
    for kind, prefix in (("lines", "lines"), ("branches", "branches")):
        for field, suffix in (("hit", "hit"), ("total", "total")):
            require(sum(item[kind][field] for item in selected) == scope.get(f"{prefix}_{suffix}", 0),
                    "Per-file RTL coverage contradicts LCOV scope")
    return sorted(selected, key=lambda item: item["source_path"])


def core_data(base: Path, root: Path, *, suite_override: str | None = None,
              trace_tests: frozenset[str] = frozenset()) -> tuple[list[dict], list[dict], list[dict], list[str]]:
    summary = read_json(base / "summary.json")
    rows, coverage, waves, tools = [], [], [], []
    for report in summary["reports"]:
        raw = read_json(inside(base, report["report_input"]))
        require(raw.get("status") in ("PASS", "FAIL") and raw.get("simulator") == "verilator", "Completed real Verilator reports are required")
        raw_rows = {(r["test"], r["seed"]): r for r in raw["runs"]}
        require(len(raw_rows) == len(raw["runs"]) == len(report["runs"]), "Duplicate or missing regression rows")
        variant = report["rtl_variant"]
        require(variant in ("fixed", "upstream"), "Unknown UART variant")
        suite = suite_override or ("uart_ral" if all(r["test"] == "uart_ral_test" for r in report["runs"]) else "uart_core")
        uvm_version = report.get("build_source_snapshot", {}).get("uvm_version")
        tools.extend([report.get("tool_version"), "Accellera UVM " + uvm_version if uvm_version else None])
        for row in report["runs"]:
            actual = raw_rows[(row["test"], row["seed"])]
            require(row["status"] == actual["status"], "Summary changed a raw result")
            log = inside(base, row["transcript"])
            checked = validate_transcript(actual, log.read_text(encoding="utf-8"))
            require(checked["uvm"] == row["uvm"] and checked["scoreboard"] == row.get("scoreboard"), "Dashboard counts contradict the original log")
            run_id = f"{suite}:{variant}:{row['test']}:{row['seed']}"
            stats = checked["scoreboard"] or {}
            record = {"id": run_id, "suite_id": suite, "variant": variant, "test": row["test"], "seed": row["seed"],
                      "raw_status": row["status"], "classification": None,
                      "expected": (variant == "upstream" and row["test"] in REQUIREMENTS and row["status"] == "FAIL"
                                   and checked["uvm"]["error"] is not None and checked["uvm"]["error"] > 0
                                   and checked["uvm"]["fatal"] == 0 and actual.get("returncode") == 0 and not actual.get("timed_out")),
                      "metrics": {"tx": stats.get("tx"), "rx": stats.get("rx"), "errors": checked["uvm"]["error"],
                                  "fatals": checked["uvm"]["fatal"], "warnings": checked["uvm"]["warning"],
                                  "duration_s": row.get("elapsed_seconds")},
                      "log_url": href(log, root), "report_url": href(inside(base, report["report_input"]), root)}
            rows.append(record)
            historical_trace = not suite_override and row["seed"] == 1 and (
                row["test"] in ("uart_error_test", "uart_error_association_test")
                or variant == "fixed" and row["test"] == "uart_reset_test")
            if row.get("waveform") and (historical_trace or row["test"] in trace_tests):
                path = inside(base, row["waveform"])
                require(digest(path) == row["waveform_sha256"], "Waveform digest mismatch")
                waves.append(waveform(path, id=run_id, title=f"{variant} / {row['test']} / seed {row['seed']}", run_id=run_id, url=href(path, root)))
        measured = report.get("coverage")
        if not measured:
            continue
        native_path = inside(base, measured["merged_database_input"])
        native = native_summary(parse_records(native_path))
        functional = native["functional"]
        require(all(functional[key] == measured["functional"][key] for key in ("bins_hit", "bins_total")), "Coverage bins contradict the native database")
        lcov_path = inside(base, measured["lcov_input"])
        lcov = lcov_summary(lcov_path)
        code = lcov["source_scopes"].get("rtl", {})
        require(code == measured["code_scopes"].get("rtl", {}), "RTL coverage contradicts LCOV")
        groups = []
        for name, values in functional["by_point"].items():
            label = name.split("::")[-1]
            groups.append({"id": name, "title": label, "hit": values["bins_hit"], "total": values["bins_total"]})
        gaps = []
        for index, gap in enumerate(functional["uncovered_bins"]):
            diagnostic = "invalid_pending" in gap["hierarchy"]
            relative = "tb/" + gap["file"].replace("\\", "/").split("/tb/", 1)[1] if "/tb/" in gap["file"].replace("\\", "/") else None
            gaps.append({"id": f"gap-{index}", "group": gap["hierarchy"].split("::")[-1], "bin": gap["name"],
                         "hits": gap["hits"], "at_least": gap["at_least"],
                         "reason": "无效中断编码诊断项；修复版正确行为不应命中，仍保留在分母。" if diagnostic and variant == "fixed" else "原生数据库未记录达到阈值的命中；需按需求分析可达性。",
                         "source_path": relative, "source_line": gap.get("line")})
        coverage.append({"id": suite + ":" + variant, "title": f"{suite} / {variant}", "suite_id": suite, "variant": variant,
                         "scope": "Only PASS runs in this profile; RTL source files only for LCOV",
                         "note": "不同套件、不同 RTL 的覆盖分母独立；不对它们相加或用差值推断质量。",
                         "metrics": {"functional_bins": {"hit": functional["bins_hit"], "total": functional["bins_total"]},
                                     "rtl_lines": {"hit": code.get("lines_hit"), "total": code.get("lines_total")},
                                     "rtl_branches": {"hit": code.get("branches_hit"), "total": code.get("branches_total")}},
                         "groups": groups, "gaps": gaps,
                         "evidence_urls": [{"label": "原生 coverage.dat", "url": href(native_path, root)},
                                           {"label": "LCOV", "url": href(inside(base, measured["lcov_input"]), root)},
                                           {"label": "覆盖统计 JSON", "url": href(inside(base, measured["summary_input"]), root)}]})
        code_files = coverage_code_files(base, report, lcov_path, lcov)
        if code_files is not None:
            coverage[-1]["code_files"] = code_files
    return rows, coverage, waves, [tool for tool in dict.fromkeys(tools) if tool]


def rx_transcript(row: dict, root: Path) -> str:
    transcript = inside(root, row["log_url"]).read_text(encoding="utf-8")
    require(f"[UART_UVM_TEST_PASS] {row['test']} completed with scoreboard checks" in transcript,
            f"RX PASS transcript names a different test: {row['id']}")
    return transcript


def rx_readbacks(row: dict, wave: dict, expected: list[int]) -> list[dict]:
    reads = [event for event in wave["apb_events"] if event["register"] == "RBR" and event["write"] is False]
    require(len(reads) == len(expected) and all(event["status"] == "OK" and
            int(event["read_data"], 16) == value for event, value in zip(reads, expected)),
            f"RX waveform disagrees with expected RBR order: {row['id']}")
    return reads


def annotate_rx_trace(row: dict, wave: dict, root: Path) -> None:
    """Confirm the logged case and identify its actual APB readback in the VCD."""
    transcript = rx_transcript(row, root)
    case = row["test"]
    if case == "uart_rx_glitch_test":
        marker = "[RX_GLITCH_CHECKS]"
        diagnostic = r"Pulse cycles: 1, [0-9]+, [0-9]+\. Recovery byte: a6"
        expected = [0xA6]
    else:
        marker = "[SB_RX_OVERLOAD]"
        diagnostic = r"pin_frames=24 retained_expected=17 dropped_expected=7"
        expected = [*range(0x40, 0x51), 0xD3]
    markers = [line for line in transcript.splitlines() if marker in line and re.search(diagnostic, line, re.IGNORECASE)]
    require(len(markers) == 1,
            f"RX coverage evidence lacks its named diagnostic: {row['id']}")
    reads = rx_readbacks(row, wave, expected)
    row["diagnostic_excerpt"] = markers
    wave["rx_focus_event_id"] = reads[0]["id"]
    if case == "uart_rx_overload_test":
        # See the retained reads and recovery sentinel together when opening the trace.
        wave["default_window"] = [max(0, reads[0]["start"] - 250), min(wave["range"][1], reads[-1]["end"] + 250)]
    else:
        wave["default_window"] = wave["range"]


def rx_log_records(transcript: str, marker: str, fields: str) -> list[re.Match]:
    return list(re.finditer(r"^UVM_INFO[^\r\n]*\[" + marker + r"\] " + fields + r"\s*$", transcript, re.MULTILINE))


def rx_phase_points(row: dict, wave: dict, transcript: str, rx: list) -> None:
    markers = rx_log_records(transcript, "RX_PHASE_SAMPLE",
                             r"bit_cycles=(\d+) phase_ps=(\d+) width_ps=(\d+) low_samples=(\d+) outcome=(ACCEPT|REJECT)")
    recovery = rx_log_records(transcript, "RX_PHASE_RECOVERY", r"bit_cycles=(\d+) byte=([0-9a-fA-F]{2})")
    summary = rx_log_records(transcript, "RX_PHASE_SWEEP", r"points=40 accepted=20 rejected=20 recovery=2 compared=22")
    phases = (1500, 4000, 6500, 9000)
    clock_ps = 10000
    periods = (32, 48)
    grid = {(cycles, phase, cycles * clock_ps // 2 + offset) for cycles in periods for phase in phases
            for offset in (-5000, 0, 5000, 10000, 15000)}
    identity = [tuple(map(int, record.groups()[:3])) for record in markers]
    require(len(identity) == len(grid) and set(identity) == grid and len(summary) == 1 and
            tuple(int(match[1]) for match in recovery) == periods,
            f"RX pulse test does not contain the recorded width/phase grid and recovery: {row['id']}")
    # Anchor the pulse widths and phase offsets to a PCLK edge in the decoded VCD.
    require(bool(wave["apb_events"]), f"RX pulse trace has no PCLK reference transaction: {row['id']}")
    pclk_fall_ps = round(wave["apb_events"][0]["start"] * 1000) - clock_ps // 2
    pulses = [(round(start * 1000), round(end * 1000)) for (start, level), (end, next_level) in zip(rx, rx[1:])
              if level == "0" and next_level == "1" and (round(start * 1000) - pclk_fall_ps) % clock_ps in phases]
    require(len(pulses) == len(markers), f"RX VCD must record all 40 phase-shifted pulses: {row['id']}")
    points = []
    for record, (start, end) in zip(markers, pulses):
        cycles, phase, width, samples = map(int, record.groups()[:4])
        first_rise = (clock_ps // 2 - phase) % clock_ps
        actual_samples = (end - start - first_rise + clock_ps - 1) // clock_ps
        require((start - pclk_fall_ps) % clock_ps == phase and end - start == width and samples == actual_samples and
                (record[5] == "ACCEPT") == (actual_samples > cycles // 2),
                f"RX pulse width, phase or sampled outcome disagrees with VCD: {row['id']}")
        points.append({"bit_cycles": cycles, "phase_ps": phase, "width_ps": width, "low_samples": samples,
                       "status": record[5], "start_ns": start / 1000, "end_ns": end / 1000})
    expected = []
    for record in recovery:
        cycles = int(record[1])
        expected.extend(0xFF for point in points if point["bit_cycles"] == cycles and point["status"] == "ACCEPT")
        expected.append(int(record[2], 16))
    reads = rx_readbacks(row, wave, expected)
    row["diagnostic_excerpt"] = [summary[0][0].strip(), *[record[0].strip() for record in recovery]]
    row["rx_phase_points"] = points
    wave["rx_focus_event_id"] = reads[0]["id"]
    wave["default_window"] = [max(0, points[0]["start_ns"] - 50), min(wave["range"][1], reads[0]["end"] + 250)]


def rx_concurrent_points(row: dict, wave: dict, transcript: str, rx: list) -> None:
    overlap = rx_log_records(transcript, "RX_CONCURRENT_OVERLAP",
                             r"round=(\d+) frame=([0-9a-fA-F]{2}) rbr=([0-9a-fA-F]{2}) rx_start_ns=(\d+) rbr_complete_ns=(\d+) rx_stop_center_ns=(\d+)")
    summary = rx_log_records(transcript, "RX_CONCURRENT_SUMMARY",
                             r"pin_frames=26 rbr_checked=22 dropped_expected=4 overlaps=2 recovery=[dD]3")
    require(len(overlap) == 2 and len(summary) == 1, f"RX concurrency trace lacks the two measured overlaps: {row['id']}")
    reads = rx_readbacks(row, wave, [*range(0x40, 0x51), *range(0xB1, 0xB5), 0xD3])
    points = []
    times = [time for time, _ in rx]
    for (checked_round, checked_frame, checked_rbr), record in zip(((1, 0xB1, 0x41), (2, 0xB3, 0x43)), overlap):
        observed_round, frame, rbr = int(record[1]), int(record[2], 16), int(record[3], 16)
        start, complete, stop = map(int, record.groups()[3:])
        event = reads[checked_rbr - 0x40]
        require((observed_round, frame, rbr) == (checked_round, checked_frame, checked_rbr) and
                event["end"] == complete and start < complete < stop and stop - start == 3040,
                f"RX overlap log does not match a decoded APB completion: {row['id']}")
        sampled = [rx[bisect_right(times, start + 480 + i * 320) - 1][1] for i in range(8)]
        fall = bisect_right(times, start) - 1
        require(fall > 0 and rx[fall] == [start - 5, "0"] and rx[fall - 1][1] == "1" and
                rx[bisect_right(times, stop) - 1][1] == "1" and all(value in ("0", "1") for value in sampled) and
                int("".join(reversed(sampled)), 2) == frame,
                f"RX overlap window does not match the sampled UART frame: {row['id']}")
        points.append({"round": checked_round, "frame": record[2], "rbr": record[3], "start_ns": start,
                       "complete_ns": complete, "stop_ns": stop, "event_id": event["id"]})
    row["diagnostic_excerpt"] = [record[0].strip() for record in [*overlap, *summary]]
    row["rx_concurrent_points"] = points
    wave["rx_focus_event_id"] = points[0]["event_id"]
    wave["default_window"] = [max(0, points[0]["start_ns"] - 100), min(wave["range"][1], points[0]["stop_ns"] + 100)]


def annotate_rx_stress_trace(row: dict, wave: dict, root: Path) -> None:
    transcript = rx_transcript(row, root)
    serial = next((signal["events"] for signal in wave["signals"] if signal["id"] == "uart.rx"), [])
    require(bool(serial), f"RX stress VCD lacks sampled serial RX: {row['id']}")
    audit = rx_phase_points if row["test"] == "uart_rx_phase_sweep_test" else rx_concurrent_points
    audit(row, wave, transcript, serial)


def annotate_rx_tolerance_trace(row: dict, wave: dict, root: Path) -> None:
    transcript = rx_transcript(row, root)
    samples = rx_log_records(transcript, "RX_BAUD_SAMPLE",
                             r"bit_cycles=(\d+) nominal_ps=(\d+) tx_ps=(\d+) offset_pct=(-?\d+) phase_ps=(\d+) "
                             r"payload=([0-9a-fA-F]{2}) lsr=([0-9a-fA-F]{2}) rbr=([0-9a-fA-F]{2}) rbr_valid=([01]) "
                             r"start_ps=(\d+) rbr_complete_ps=(\d+) outcome=(CORRECT|DATA_MISMATCH|FRAME_ERROR|NO_RX)")
    recovery = rx_log_records(transcript, "RX_BAUD_RECOVERY",
                              r"bit_cycles=(\d+) payload=([0-9a-fA-F]{2}) rbr=([0-9a-fA-F]{2})")
    summary = rx_log_records(transcript, "RX_BAUD_SWEEP",
                             r"points=(\d+) correct=(\d+) data_mismatch=(\d+) frame_error=(\d+) no_rx=(\d+) nominal=(\d+) recovery=(\d+)")
    phases = (1500, 4000, 6500, 9000)
    cycles = (32, 48)
    outcomes = ("CORRECT", "DATA_MISMATCH", "FRAME_ERROR", "NO_RX")
    payloads = {int(record[6], 16) for record in samples}
    grid = {(bit, offset, phase, payload) for bit in cycles for offset in range(-8, 9) for phase in phases for payload in payloads}
    identity = {(int(record[1]), int(record[4]), int(record[5]), int(record[6], 16)) for record in samples}
    counts = Counter(record[12] for record in samples)
    nominal_correct = sum(int(record[4]) == 0 and record[12] == "CORRECT" for record in samples)
    require(len(payloads) == 2 and len(samples) == len(identity) == 272 and identity == grid and nominal_correct == 16 and
            tuple(int(record[1]) for record in recovery) == cycles and all(record[2].lower() == record[3].lower() for record in recovery) and
            len(summary) == 1 and tuple(map(int, summary[0].groups())) == (272, *(counts[tag] for tag in outcomes), 16, 2),
            f"RX baud sweep does not contain the recorded grid, nominal and recovery results: {row['id']}")
    serial = next((signal["events"] for signal in wave["signals"] if signal["id"] == "uart.rx"), [])
    require(bool(serial) and bool(wave["apb_events"]), f"RX baud trace lacks serial edges or an APB clock reference: {row['id']}")
    times = [round(time * 1000) for time, _ in serial]
    pclk_fall = round(wave["apb_events"][0]["start"] * 1000) - 5000
    expected_reads = [(record.start(), int(record[8], 16)) for record in samples if record[9] == "1"]
    expected_reads.extend((record.start(), int(record[3], 16)) for record in recovery)
    reads = rx_readbacks(row, wave, [value for _, value in sorted(expected_reads)])
    reads_at = {round(event["end"] * 1000): event for event in reads}
    lsr_readbacks = [(round(event["end"] * 1000), int(event["read_data"], 16), event["id"]) for event in wave["apb_events"]
                     if event["register"] == "LSR" and event["write"] is False and event["status"] == "OK"]
    lsr_times = [timestamp for timestamp, _, _ in lsr_readbacks]
    starts = [int(sample[10]) for sample in samples]
    require(starts == sorted(set(starts)), f"RX baud evidence repeats or reorders measured frame starts: {row['id']}")
    points = []
    for index, sample in enumerate(samples):
        bit_cycles, nominal, tx_period, offset, phase = map(int, sample.groups()[:5])
        payload, lsr, rbr = (int(sample[index], 16) for index in (6, 7, 8))
        valid = sample[9] == "1"
        start, complete = int(sample[10]), int(sample[11])
        next_start = starts[index + 1] if index + 1 < len(starts) else round(wave["range"][1] * 1000)
        outcome = sample[12]
        require(nominal == bit_cycles * 10000 and tx_period == (nominal * 100 + (100 + offset) // 2) // (100 + offset) and
                (start - pclk_fall) % 10000 == phase,
                f"RX baud trace timing disagrees with the logged offset or phase: {row['id']}")
        bits = [0, *(payload >> bit & 1 for bit in range(8)), 1]
        expected_edges = [(start + slot * tx_period, str(bit)) for slot, bit in enumerate(bits) if slot == 0 or bit != bits[slot - 1]]
        first = bisect_left(times, start)
        last = bisect_left(times, start + 10 * tx_period)
        actual_edges = [(times[i], serial[i][1]) for i in range(first, last)]
        require(first > 0 and serial[first - 1][1] == "1" and actual_edges == expected_edges,
                f"RX on-wire transitions disagree with the measured independent-baud stimulus: {row['id']}")
        status_index = bisect_right(lsr_times, start)
        require(status_index < len(lsr_readbacks), f"RX baud frame lacks a subsequent APB LSR read: {row['id']}")
        lsr_time, lsr_data, lsr_event_id = lsr_readbacks[status_index]
        require(start + 10 * tx_period < lsr_time < next_start and lsr_data == lsr,
                f"RX baud status differs from the same frame's completed APB LSR read: {row['id']}")
        expected = "NO_RX" if not valid else "FRAME_ERROR" if lsr & 8 else "CORRECT" if rbr == payload else "DATA_MISMATCH"
        event = reads_at.get(complete) if valid else None
        matched_read = (event is not None and lsr_time < complete < next_start and int(event["read_data"], 16) == rbr
                        if valid else complete == rbr == 0)
        require(outcome == expected and valid == bool(lsr & 1) and (lsr & 4) == 0 and matched_read,
                f"RX log outcome disagrees with the sampled control/status or APB readback: {row['id']}")
        points.append({"bit_cycles": bit_cycles, "nominal_ps": nominal, "tx_ps": tx_period, "offset_pct": offset,
                       "phase_ps": phase, "payload": sample[6].upper(), "lsr": sample[7].upper(), "rbr": sample[8].upper() if valid else None,
                       "start_ps": start, "lsr_complete_ps": lsr_time, "rbr_complete_ps": complete if valid else None,
                       "outcome": outcome, "event_id": event["id"] if event else lsr_event_id})
    row["diagnostic_excerpt"] = [summary[0][0].strip(), *[record[0].strip() for record in recovery]]
    row["rx_tolerance_points"] = points
    wave["rx_focus_event_id"] = reads[0]["id"]
    wave["default_window"] = [max(0, points[0]["start_ps"] / 1000 - 100), min(wave["range"][1], reads[0]["end"] + 200)]


def rx_campaign_data(base: Path, root: Path, *, baseline_profile_id: str, baseline_report_url: str,
                     baseline_size: int, suite_id: str, added_tests: frozenset[str]) -> tuple[list[dict], dict, list[dict], list[dict], dict]:
    """Verify the full expanded matrix while publishing only newly added run rows."""
    inputs = verify_bundle(base, root)
    archived = {entry["path"] for entry in inputs}
    baseline_report = read_json(inside(root, baseline_report_url))
    baseline_rows = baseline_report["runs"]
    baseline_identities = {(row["test"], row["seed"]) for row in baseline_rows}
    require(baseline_report["status"] == "PASS" and baseline_report["rtl_variant"] == "fixed" and
            len(baseline_rows) == len(baseline_identities) == baseline_size and all(row["status"] == "PASS" for row in baseline_rows),
            f"RX comparison requires the {baseline_size} PASS archived fixed UART runs")
    added_identities = {(test, seed) for test in added_tests for seed in (1, 2, 3)}
    expanded_size = baseline_size + len(added_identities)
    full_rows, profiles, waves, _ = core_data(base, root, suite_override=suite_id, trace_tests=added_tests)
    identities = {(row["test"], row["seed"]) for row in full_rows}
    require(len(full_rows) == len(identities) == expanded_size and identities == baseline_identities | added_identities and
            all(row["raw_status"] == "PASS" and row["variant"] == "fixed" for row in full_rows),
            f"RX expanded coverage requires all {expanded_size} fixed-RTL test/seed pairs to PASS")
    require(len(profiles) == 1, "RX expanded coverage requires one native coverage profile")
    for row in full_rows:
        require(row["log_url"] in archived and row["report_url"] in archived, "RX report or transcript is missing from the evidence manifest")
    new_rows = [row for row in full_rows if (row["test"], row["seed"]) in added_identities]
    require(len(waves) == len(new_rows) and {wave["run_id"] for wave in waves} == {row["id"] for row in new_rows} and
            all(wave["source"]["url"] in archived for wave in waves), "Every added RX run needs its same-run hashed VCD")
    waves_by_run = {wave["run_id"]: wave for wave in waves}
    audit_trace = {RX_AUGMENTATION_SUITE: annotate_rx_trace, RX_STRESS_SUITE: annotate_rx_stress_trace,
                   RX_TOLERANCE_SUITE: annotate_rx_tolerance_trace}[suite_id]
    for row in new_rows:
        audit_trace(row, waves_by_run[row["id"]], root)
    expanded = profiles[0]
    require(all(item["url"] in archived for item in expanded["evidence_urls"]), "RX coverage input is missing from the evidence manifest")
    expanded_report_url = full_rows[0]["report_url"]
    require(all(row["report_url"] == expanded_report_url for row in full_rows), "RX comparison expects a single expanded regression report")
    expanded_report = read_json(inside(root, expanded_report_url))

    def rtl_identity(report):
        return {item["path"]: item["sha256"] for item in report["source_manifest"]["project_files"]
                if item["path"].startswith("rtl_fixed/")}

    expanded_coverage = expanded_report["coverage"]
    native_inputs = {run.get("coverage_file") for run in expanded_report["runs"]}
    require(expanded_coverage["status"] == "EXPORTED" and len(native_inputs) == expanded_size and None not in native_inputs and
            len(expanded_coverage["inputs"]) == expanded_size and set(expanded_coverage["inputs"]) == native_inputs,
            f"RX expanded native coverage must merge exactly the {expanded_size} passing runs")
    baseline_rtl = rtl_identity(baseline_report)
    require(bool(baseline_rtl) and rtl_identity(expanded_report) == baseline_rtl,
            "RX comparison needs byte-identical fixed RTL snapshots")
    inherited = "原核心" if suite_id == RX_AUGMENTATION_SUITE else "前一轮"
    expanded.update(scope=f"仅合并扩展报告中的 {expanded_size} 次 PASS，包含 {baseline_size} 个{inherited}测试/seed 组合与 {len(new_rows)} 次新增 RX 运行。",
                    note="覆盖分母按本次原生数据库记录。新增 RX 运行在回归表中单独列出，原核心归档保持可查。",
                    recorded_pass_runs=len(full_rows))
    comparison = {
        "baseline": {"profile_id": baseline_profile_id, "report_url": baseline_report_url, "runs": len(baseline_rows)},
        "expanded": {"profile_id": expanded["id"], "report_url": expanded_report_url, "runs": len(full_rows)},
        "added_run_ids": [row["id"] for row in new_rows],
    }
    return new_rows, expanded, waves, inputs, comparison


def rx_formal_data(base: Path, root: Path) -> tuple[dict, list[dict]]:
    """Check archived solver outcomes before displaying the formal result by mode."""
    inputs = verify_bundle(base, root)
    archived = {item["path"] for item in inputs}

    def verified_file(name: str) -> Path:
        path = inside(base, name)
        require(href(path, root) in archived, f"RX formal file is missing from the evidence manifest: {name}")
        return path

    def phrase(value, field: str) -> str:
        require(isinstance(value, str) and bool(value.strip()), f"RX formal {field} is required")
        return value

    report_path = verified_file("report.json")
    report = read_json(report_path)
    name = phrase(report.get("name"), "name")
    scope = phrase(report.get("scope"), "scope")
    tools = report.get("tools")
    require(isinstance(tools, dict) and bool(tools), "RX formal tools must identify the recorded toolchain")
    assumptions = report.get("assumptions")
    require(isinstance(assumptions, list) and bool(assumptions), "RX formal assumptions must be listed")
    assumptions = [phrase(value, "assumption") for value in assumptions]
    sources = []
    for source in report.get("sources", []):
        path = verified_file(source["archive_url"])
        require(digest(path) == source["sha256"], f"RX formal source digest disagrees: {source['path']}")
        sources.append({"label": phrase(source["path"], "source path"), "url": href(path, root)})
    lowered = report.get("lowered_source")
    normalization = None
    if lowered:
        lowered_path = verified_file(lowered["url"])
        require(digest(lowered_path) == lowered["sha256"], "RX formal prepared source digest disagrees")
        normalization = {"method": phrase(lowered["method"], "source normalization"), "url": href(lowered_path, root)}
    runs = report.get("runs")
    require(isinstance(runs, list) and bool(runs), "RX formal checks must be listed")
    result = []
    by_id = {}
    for run in runs:
        ident = phrase(run.get("id"), "check id")
        mode, depth, status = run.get("mode"), run.get("depth"), run.get("status")
        require(ident not in by_id and mode in ("bmc", "induction", "cover") and type(depth) is int and depth > 0 and
                status in ("PASS", "FAIL", "ERROR", "UNKNOWN"), f"Invalid RX formal check: {ident}")
        log = verified_file(run["log_url"])
        transcript = log.read_text(encoding="utf-8")
        recorded = re.findall(r"\bStatus:\s+(\w+)\s*$", transcript, re.MULTILINE)
        if status in ("PASS", "FAIL"):
            require(bool(recorded) and recorded[-1] == {"PASS": "PASSED", "FAIL": "FAILED"}[status],
                    f"RX formal status disagrees with the raw solver log: {ident}")
        if status == "PASS" and "returncode" in run:
            require(run["returncode"] == 0, f"RX formal PASS has a failed solver exit: {ident}")
        if mode == "induction" and status == "PASS":
            require("Temporal induction successful" in transcript, f"RX formal induction success was not recorded: {ident}")
        label = phrase(run.get("label", ident), "check label")
        record = {"id": ident, "label": label, "mode": mode, "depth": depth, "status": status, "log_url": href(log, root)}
        for key in ("property", "base_run_id"):
            if key in run:
                record[key] = phrase(run[key], key)
        if run.get("preparation"):
            preparation = run["preparation"]
            model = verified_file(preparation["model_url"])
            require(preparation["returncode"] == 0 and digest(model) == preparation["model_sha256"],
                    f"RX formal preparation digest or status disagrees: {ident}")
            record["model_sha256"] = preparation["model_sha256"]
            record["model_url"] = href(model, root)
            verified_file(preparation["script_url"])
            verified_file(preparation["log_url"])
        if run.get("witness_url"):
            record["witness_url"] = href(verified_file(run["witness_url"]), root)
        if mode == "cover" and status == "PASS":
            reached = [int(step) for step in re.findall(r"Reached cover statement[^\r\n]*\bstep\s+(\d+)", transcript)]
            require(bool(reached) and bool(record.get("witness_url")) and max(reached) <= depth,
                    f"RX formal cover needs a logged reachable step and archived witness: {ident}")
            record["reached_step"] = max(reached)
            require(run.get("witness_step", max(reached)) == max(reached), f"RX formal cover step disagrees with solver log: {ident}")
        result.append(record)
        by_id[ident] = record
    for record in result:
        if "base_run_id" not in record:
            continue
        prior = by_id.get(record["base_run_id"])
        require(record["mode"] == "induction" and prior and prior["mode"] == "bmc" and
                record.get("property") and record["property"] == prior.get("property") and prior["depth"] >= record["depth"],
                f"RX formal induction lacks a matching bounded base check: {record['id']}")
        same_model = bool(record.get("model_sha256")) and record["model_sha256"] == prior.get("model_sha256")
        record["unbounded"] = bool(same_model and record["status"] == prior["status"] == "PASS")
    if report.get("unbounded_proof"):
        declared = report["unbounded_proof"]
        proof = by_id.get(declared["induction_run_id"])
        require(proof is not None and proof.get("base_run_id") == declared["base_run_id"] and
                proof.get("unbounded") == declared["passed"], "RX formal unbounded status contradicts the audited run pair")
    return {"name": name, "scope": scope, "tools": tools, "assumptions": assumptions, "runs": result,
            "report_url": href(report_path, root), "sources": sources, "source_normalization": normalization}, inputs


def rx_performance_data(base: Path, root: Path) -> tuple[dict, list[dict]]:
    """Validate the timed same-binary regression pair and its archived evidence."""
    inputs = verify_bundle(base, root)
    archived = {item["path"]: item for item in inputs}

    def verified_file(relative: str) -> Path:
        path = inside(base, relative)
        require(href(path, root) in archived, f"RX performance file is missing from the manifest: {relative}")
        return path

    def duration(value, description: str) -> float:
        require(type(value) in (int, float) and math.isfinite(value) and value >= 0, f"Invalid RX performance duration: {description}")
        return value

    report_path = verified_file("report.json")
    report = read_json(report_path)
    count = report.get("testcase_count")
    require(type(report.get("schema_version")) is int and report["schema_version"] == 1 and type(count) is int and count == 60,
            "RX performance requires the complete 60-run fixed UART matrix")
    compiled_binary = report.get("compiled_binary_sha256")
    snapshot = report.get("source_snapshot_sha256")
    require(all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in (compiled_binary, snapshot)),
            "RX performance requires recorded binary and source snapshot hashes")
    consistency = report["consistency"]
    require(all(type(consistency.get(key)) is int and consistency[key] == count
                for key in ("runs", "raw_coverage_matches", "raw_vcd_matches")) and
            consistency.get("merged_database_match") is True and consistency.get("lcov_match") is True,
            "RX performance equivalence must cover all runs, coverage databases, VCDs and LCOV")
    normalized = {"schema_version": 1, "testcase_count": count, "compiled_binary_sha256": compiled_binary,
                  "source_snapshot_sha256": snapshot, "consistency": consistency,
                  "report_url": href(report_path, root)}
    side_runs = {}
    for side in ("before", "after"):
        phase = report[side]
        jobs = phase.get("run_jobs")
        require(isinstance(phase.get("label"), str) and bool(phase["label"].strip()) and type(jobs) is int and jobs > 0,
                f"Invalid RX performance execution description: {side}")
        wall = duration(phase.get("wall_seconds"), f"{side} wall time")
        require(wall > 0, f"RX performance wall time needs a measured positive duration: {side}")
        values = {"label": phase["label"], "run_jobs": jobs, "wall_seconds": wall}
        for name in ("build_seconds", "coverage_tool_seconds", "simulation_seconds"):
            if name == "simulation_seconds" and name not in phase:
                continue
            values[name] = duration(phase.get(name), f"{side} {name}")
            require(values[name] <= wall, f"RX performance phase exceeds the measured wall time: {side} {name}")
        path = verified_file(phase["raw_report"])
        raw = read_json(path)
        raw_runs = raw["runs"]
        identities = {(row["test"], row["seed"]): row for row in raw_runs}
        require(raw.get("status") == "PASS" and raw.get("rtl_variant") == "fixed" and raw.get("run_jobs", 1) == jobs and
                raw["compiled_binary"]["sha256"] == compiled_binary and raw["source_manifest"]["snapshot_sha256"] == snapshot and
                len(identities) == len(raw_runs) == count and all(row["status"] == "PASS" for row in raw_runs),
                f"RX performance execution identity disagrees with its archived matrix: {side}")
        for field, commands in (("build_seconds", raw["build"]), ("coverage_tool_seconds", raw["coverage"]["commands"])):
            actual = sum(duration(item["elapsed_seconds"], field) for item in commands)
            require(math.isclose(values[field], actual, rel_tol=0, abs_tol=0.001), f"RX performance phase time disagrees with its archived commands: {side} {field}")
        side_runs[side] = identities
        values["raw_report"] = href(path, root)
        path = verified_file(phase["timing_log"])
        timing = read_json(path)
        require(timing.get("returncode") == 0 and duration(timing.get("wall_seconds"), f"{side} timing log") == wall,
                f"RX performance wall time disagrees with the archived measurement: {side}")
        values["timing_log"] = href(path, root)
        normalized[side] = values
    require(normalized["before"]["run_jobs"] == 1 and normalized["after"]["run_jobs"] > 1,
            "RX performance comparison expects a serial and a parallel execution")
    path = verified_file(report["equivalence_url"])
    normalized["equivalence_url"] = href(path, root)
    equivalence = read_json(path)
    audited_runs = {}
    for case in equivalence["matrix"]:
        pair = (case["test"], case["seed"])
        require(pair not in audited_runs and all(isinstance(case["before"].get(key), str) and
                re.fullmatch(r"[0-9a-f]{64}", case["before"][key]) and case["before"][key] == case["after"].get(key)
                for key in ("coverage_dat_sha256", "vcd_sha256")), f"RX performance equivalence disagrees at case: {pair}")
        audited_runs[pair] = case["before"]["vcd_sha256"]
    require(len(audited_runs) == count, "RX performance equivalence must identify the full case and seed matrix")
    for metric in ("merged_database", "lcov"):
        audit = equivalence["merged"][metric]
        record = archived[href(verified_file(audit["url"]), root)]
        require(record["sha256"] == audit["before_sha256"] == audit["after_sha256"],
                f"RX performance merged evidence does not match both executions: {metric}")
    cases = []
    pairs = set()
    case_paths = set()
    for case in report["cases"]:
        test, seed = case.get("test"), case.get("seed")
        pair = (test, seed)
        require(isinstance(test, str) and bool(test.strip()) and type(seed) is int and seed > 0 and pair not in pairs,
                "Invalid or duplicated RX performance case identity")
        pairs.add(pair)
        entry = {"test": test, "seed": seed}
        for side in ("before", "after"):
            item = case[side]
            require(item.get("status") == "PASS", f"RX performance case did not pass: {side} {pair}")
            log = verified_file(item["log"])
            transcript = log.read_text(encoding="utf-8")
            original = side_runs[side].get(pair)
            require(original is not None, f"RX performance case is missing from the raw matrix: {side} {pair}")
            outcome = classify_log(transcript, original["returncode"], original["timed_out"], expected_test=test)
            require(outcome.status == "PASS", f"RX performance transcript disagrees with the selected case: {side} {pair}: {outcome.reason}")
            vcd = href(verified_file(item["vcd"]), root)
            log_path = href(log, root)
            require(log_path != vcd and not case_paths.intersection((log_path, vcd)),
                    f"RX performance cases must keep separate raw artifact paths: {side} {pair}")
            case_paths.update((log_path, vcd))
            require(archived[vcd]["sha256"] == audited_runs.get(pair), f"RX performance VCD differs from the matching equivalence record: {side} {pair}")
            values = {"log": log_path, "vcd": vcd, "status": item["status"]}
            if "elapsed_seconds" in item:
                elapsed = duration(item["elapsed_seconds"], f"{side} {pair}")
                require(elapsed <= normalized[side]["wall_seconds"] and elapsed == original["elapsed_seconds"],
                        f"RX performance case duration disagrees with its archived execution: {side} {pair}")
                values["elapsed_seconds"] = elapsed
            entry[side] = values
        cases.append(entry)
    require(len(cases) == count and all(set(runs) == pairs for runs in side_runs.values()),
            "RX performance case evidence must track the complete before and after matrix")
    normalized["cases"] = cases
    return normalized, inputs


def control_data(base: Path, root: Path) -> list[dict]:
    data = read_json(base / "summary.json")
    require(data.get("status") == "PASS", "Checker evidence did not pass its independent audit")
    controls = data["checker_sensitivity"]
    baseline = read_json(inside(base, controls["baseline_raw_report"]))
    processes = read_json(inside(base, controls["raw_report"]))
    raw_rows = {(r["phase"], r["test"], r.get("mutation")): r for r in processes["runs"]}
    result = []
    for row in controls["runs"]:
        log = inside(base, row["transcript"])
        require(digest(log) == row["transcript_sha256"], "Control transcript digest mismatch")
        raw = raw_rows[(row["phase"], row["test"], row.get("mutation"))]
        text = log.read_text(encoding="utf-8")
        negative = row["phase"] == "mutation"
        ids = ERROR_IDS.findall(text)
        if negative:
            require(row["raw_simulation_status"] == "FAIL" and row["classification"] == "DETECTED", "Fault status/classification mismatch")
            require(set(ids) == {row["intended_checker"]} and row["uvm"]["error"] > 0 and row["uvm"]["fatal"] == 0, "Fault detection is not backed by its intended error")
            require(f"[MUTATION_ACTIVE] {row['mutation']}" in text, "Fault activation is missing")
        else:
            require(row["raw_simulation_status"] == "PASS" and not ids, "Control is not a clean PASS")
        require(raw.get("returncode") == 0 and not raw.get("timed_out"), "A crash or timeout cannot be plotted as a control result")
        counts = re.findall(r"\[SB_COUNTS\].*?TX=(\d+)\s+RX=(\d+)", text)
        tx, rx = map(int, counts[-1]) if counts else (None, None)
        result.append({"id": f"fault_control:{row['phase']}:{row['test']}:{row.get('mutation') or 'clean'}:{row['seed']}",
                       "suite_id": "fault_control", "variant": "fixed", "test": row["test"], "seed": row["seed"],
                       "phase": row["phase"], "raw_status": row["raw_simulation_status"], "classification": row["classification"], "expected": negative,
                       "metrics": {"tx": tx, "rx": rx, "errors": row["uvm"]["error"], "fatals": row["uvm"]["fatal"],
                                   "duration_s": raw.get("elapsed_seconds")},
                       "log_url": href(log, root), "report_url": href(inside(base, controls["raw_report"]), root),
                       "mutation": row.get("mutation"), "intended_checker": row.get("intended_checker")})
    require(baseline.get("status") == "PASS" and len(result) == 10, "Missing fixed baseline or checker controls")
    return result


def protocol_data(base: Path, root: Path) -> tuple[list[dict], list[dict]]:
    from run_protocol_checks import assess_run

    summary = read_json(base / "summary.json")
    require(summary.get("status") == "PASS" and len(summary["runs"]) == 15, "A complete protocol audit is required")
    result, waves = [], []
    for row in summary["runs"]:
        log = inside(base, row["log"])
        require(digest(log) == row["log_sha256"], "Protocol transcript changed")
        assessment = assess_run(log.read_text(encoding="utf-8"), row["returncode"], row["timed_out"], row["test"], row["phase"] == "negative")
        require(all(assessment[key] == row[key] for key in ("raw_status", "classification", "stats", "error_ids")), "Protocol display contradicts the original transcript")
        stats = row["stats"]
        run_id = f"apb_protocol:{row['phase']}:{row['test']}:{row['seed']}"
        result.append({"id": run_id, "suite_id": "apb_protocol", "variant": "agent", "test": row["test"], "seed": row["seed"],
                       "phase": row["phase"], "raw_status": row["raw_status"], "classification": row["classification"], "expected": row["phase"] == "negative",
                       "metrics": {"errors": row["uvm_errors"], "fatals": row["uvm_fatals"], "apb_completed": stats["completed"],
                                   "apb_reads": stats["reads"], "apb_writes": stats["writes"], "max_wait": stats["max_wait"],
                                   "reset_aborts": stats["reset_aborts"], "timeout_aborts": stats["timeout_aborts"]},
                       "log_url": href(log, root), "report_url": href(inside(base, summary["raw_audit"]), root)})
        if row.get("waveform_file"):
            path = inside(base, row["waveform_file"])
            decoded = waveform(path, id=run_id, title=f"APB / {row['test']} / {row['phase']} / seed {row['seed']}",
                               run_id=run_id, url=href(path, root), uart_registers=False)
            completed = [event for event in decoded["apb_events"] if event["status"] in ("OK", "SLVERR")]
            require(len(completed) == stats["completed"], "VCD APB completion count differs from the independent monitor")
            for wait in (0, 1, 3, 7):
                require(sum(event["wait_cycles"] == wait for event in completed) == stats[f"wait{wait}"],
                        "VCD APB wait histogram differs from the independent monitor")
            waves.append(decoded)
    return result, waves


def architecture(source_url) -> dict:
    definitions = [
        ("sequence", "Test / Sequence", "可复用激励", 30, 55, "tb/test/uart_tests.sv"),
        ("apb_driver", "APB Driver", "Setup / Access / wait / abort", 260, 55, "tb/apb_agent/apb_driver.sv"),
        ("dut", "APB UART DUT", "仅选择原版或修复版", 490, 55, "rtl_fixed/apb_uart.sv"),
        ("tx_monitor", "TX Pin Monitor", "独立引脚解码", 720, 55, "tb/uart_agent/uart_monitor.sv"),
        ("ral", "DLAB-aware RAL", "锁住切 bank 与恢复", 30, 235, "tb/ral/uart_dlab_frontdoor.sv"),
        ("apb_monitor", "APB Monitor", "仅发布已完成事务", 260, 235, "tb/apb_agent/apb_monitor.sv"),
        ("scoreboard", "Scoreboard", "独立数据与 FIFO 周期模型", 490, 235, "tb/scoreboard/apb_uart_scoreboard.sv"),
        ("coverage", "Coverage", "原生 bin 与独立 LCOV", 720, 235, "tb/coverage/apb_uart_coverage.sv"),
        ("predictor", "RAL Predictor", "实际 APB 驱动 mirror", 30, 415, "tb/ral/uart_bank_predictor.sv"),
        ("uart_driver", "UART RX Driver", "正常与错误帧注入", 260, 415, "tb/uart_agent/uart_driver.sv"),
        ("rx_monitor", "RX Pin Monitor", "独立接收帧观测", 490, 415, "tb/uart_agent/uart_monitor.sv"),
        ("slave", "APB test slave", "独立协议套件；替代 UART", 720, 415, "tb/protocol/apb_programmable_slave.sv"),
    ]
    nodes = [{"id": id, "label": label, "detail": detail, "x": x, "y": y, "width": 200, "height": 84, "source_url": source_url(path)}
             for id, label, detail, x, y, path in definitions]
    edges = [("sequence", "apb_driver"), ("apb_driver", "dut"), ("dut", "tx_monitor"), ("tx_monitor", "scoreboard"),
             ("apb_driver", "apb_monitor"), ("apb_monitor", "scoreboard"), ("apb_monitor", "coverage"),
             ("apb_monitor", "predictor"), ("predictor", "ral"), ("ral", "apb_driver"),
             ("uart_driver", "dut"), ("uart_driver", "rx_monitor"), ("rx_monitor", "scoreboard"), ("rx_monitor", "coverage"),
             ("apb_driver", "slave")]
    return {"nodes": nodes, "edges": [{"from": a, "to": b} for a, b in edges]}


def defects(rows: list[dict], source_url) -> list[dict]:
    definitions = [
        ("parity", "校验错误标记", "uart_parity_requirement_test", "校验位错误应使对应接收字节的 PE 可见。", "uart_rx.sv", "原版提交数据早于校验检查，且错误状态通路未完整保留。", "在 parity/stop 检查后提交带错误标记的数据。"),
        ("framing", "低停止位检测", "uart_framing_requirement_test", "低停止位应产生 framing error。", "uart_rx.sv", "停止位及 FE 的需求检查失败。", "显式检查停止位并随字节保存 FE。"),
        ("association", "错误与 FIFO 字节关联", "uart_error_association_test", "正常 / 错误 / 正常帧的状态必须跟随对应 FIFO 队首字节。", "apb_uart.sv", "错误状态无法与每个接收字节正确关联。", "RX FIFO 保存数据及 PE/FE，并从队首生成状态。"),
        ("irq", "RX 中断与确认", "uart_irq_requirement_test", "门限、优先级、确认与撤销必须满足记录的接口需求。", "uart_interrupt.sv", "RX 接线与无中断编码、确认/重触发行为存在失败。", "修复 RX 连接、优先级和来源各自的确认规则。"),
    ]
    result = []
    for id, title, test, summary, file, before, after in definitions:
        selected = [r for r in rows if r["test"] == test and r["suite_id"] == "uart_core"]
        links = [{"label": f"{variant} / seed {r['seed']} / {r['raw_status']}", "url": r["log_url"]}
                 for variant in ("upstream", "fixed") for r in selected if r["variant"] == variant and r["seed"] == 1]
        result.append({"id": id, "title": title, "summary": summary, "test_ids": [test], "suite_ids": ["uart_core"],
                       "upstream": {"description": before, "source_url": source_url("rtl/" + file)},
                       "fixed": {"description": after, "source_url": source_url("rtl_fixed/" + file)}, "evidence_urls": links})
    return result


def bind_verification_plan(plan: dict, rows: list[dict]) -> dict:
    """Bind authored points to exact archived IDs, without judging run results."""
    require(isinstance(plan, dict) and isinstance(plan.get("groups"), list), "Verification plan groups must be a list")
    suites = {}
    for row in rows:
        suites.setdefault(row.get("suite_id"), []).append(row)

    def string(value, field):
        require(isinstance(value, str) and bool(value.strip()), f"Verification plan {field} must be a nonempty string")
        return value

    def strings(value, field):
        require(isinstance(value, list), f"Verification plan {field} must be a list")
        return list(dict.fromkeys(string(item, field) for item in value))

    groups, group_ids, item_ids = [], set(), set()
    for group in plan["groups"]:
        require(isinstance(group, dict), "Verification plan groups must be objects")
        group_id = string(group.get("id"), "group id")
        require(group_id not in group_ids, f"Duplicate verification plan group id: {group_id}")
        group_ids.add(group_id)
        require(isinstance(group.get("items"), list), "Verification plan items must be a list")
        items = []
        for item in group["items"]:
            require(isinstance(item, dict), "Verification plan items must be objects")
            item_id = string(item.get("id"), "item id")
            require(item_id not in item_ids, f"Duplicate verification plan item id: {item_id}")
            item_ids.add(item_id)
            require(isinstance(item.get("checks"), list), "Verification plan checks must be a list")
            checks, selected = [], set()
            for check in item["checks"]:
                require(isinstance(check, dict), "Verification plan checks must be objects")
                suite = string(check.get("suite_id"), "suite_id")
                tests = strings(check.get("tests"), "tests")
                bound = {"suite_id": suite, "tests": tests}
                for name in ("phases", "variants"):
                    if name in check:
                        bound[name] = strings(check[name], name)
                matches = [row for row in suites.get(suite, []) if row.get("test") in tests
                           and ("phases" not in bound or row.get("phase") in bound["phases"])
                           and ("variants" not in bound or row.get("variant") in bound["variants"])]
                run_ids = list(dict.fromkeys(row["id"] for row in matches))
                found = {row.get("test") for row in matches}
                missing_tests = [test for test in tests if test not in found]
                bound.update(run_ids=run_ids, missing_tests=missing_tests,
                             binding_status="unrecorded" if not run_ids else "partial" if missing_tests else "recorded")
                selected.update(run_ids)
                checks.append(bound)
            run_ids = list(dict.fromkeys(row["id"] for row in rows if row["id"] in selected))
            items.append({"id": item_id, "title": string(item.get("title"), "item title"),
                          "summary": string(item.get("summary"), "item summary"), "checks": checks, "run_ids": run_ids,
                          "binding_status": "unrecorded" if not run_ids else
                          "recorded" if all(check["binding_status"] == "recorded" for check in checks) else "partial"})
        groups.append({"id": group_id, "title": string(group.get("title"), "group title"), "items": items})
    return {"groups": groups}


def failure_excerpt(text: str) -> list[str]:
    """Keep the first three actual severity records, not report-summary counts."""
    result = []
    for line in text.splitlines():
        if FAILURE_RECORD.match(line):
            result.append(line if len(line) <= 500 else line[:499] + "…")
            if len(result) == 3:
                break
    return result


def append_recovered_waveforms(base: Path, root: Path, rows: list[dict], waves: list[dict], inputs: list[dict]) -> None:
    """Append only independently verified bytes from the original failed run."""
    links = recovered_wave_links(base, root)
    if not links:
        return
    by_id = {row["id"]: row for row in rows}
    rendered = {wave["run_id"] for wave in waves}

    def add_input(path: Path, expected: dict | None = None):
        measured = {"path": href(path, root), "sha256": digest(path), "bytes": path.stat().st_size}
        if expected is not None:
            require(all(measured[key] == expected[key] for key in ("sha256", "bytes")), "Recovered VCD bytes changed")
        existing = next((entry for entry in inputs if entry["path"] == measured["path"]), None)
        require(existing is None or existing == measured, "Recovered input conflicts with an archived input")
        if existing is None:
            inputs.append(measured)

    add_input(inside(base, "recovered-vcd/index.json"))
    for run_id, entry in links.items():
        row = by_id.get(run_id)
        require(row is not None and row["suite_id"] == "uart_core" and row["variant"] == "upstream"
                and row["raw_status"] == "FAIL" and run_id not in rendered, "Recovered VCD does not name one unrendered original failure")
        path = inside(root, entry["url"])
        add_input(path, entry)
        decoded = waveform(path, id=run_id, title=f"upstream / {row['test']} / seed {row['seed']}", run_id=run_id, url=href(path, root))
        require(decoded["source"]["sha256"] == entry["sha256"], "Recovered VCD changed during decoding")
        decoded["source"]["recovered"] = True
        waves.append(decoded)
        rendered.add(run_id)


def annotate_failures(root: Path, rows: list[dict], waves: list[dict]) -> None:
    rendered = {wave["run_id"] for wave in waves}
    for row in rows:
        if row["raw_status"] != "FAIL" or not row.get("log_url"):
            continue
        excerpts = failure_excerpt(inside(root, row["log_url"]).read_text(encoding="utf-8"))
        if excerpts:
            row["failure_excerpt"] = excerpts
        if row["id"] in rendered:
            row.pop("waveform_unavailable", None)
            continue
        if row["suite_id"] == "fault_control" and row.get("phase") == "mutation":
            reason = "该次故障注入未启用 TRACE，原始运行没有生成 VCD。"
        elif row["suite_id"] == "apb_protocol" and row.get("seed") in (2, 3):
            reason = "该次 APB seed 2/3 的原始 VCD 未保留在证据包中；已归档的是 seed 1 波形。"
        else:
            reason = "当前证据包没有该次运行可解码的原始 VCD，仍可核对同次日志。"
        row["waveform_unavailable"] = reason


def append_reproductions(root: Path, rows: list[dict], waves: list[dict], inputs: list[dict]) -> list[dict]:
    """Show new TRACE executions separately from original archived waveforms."""
    records, verified_inputs = reproduction_evidence(root / "reproductions", root)
    by_id = {row["id"]: row for row in rows}
    wave_ids = {wave["id"] for wave in waves}
    input_paths = {entry["path"]: entry for entry in inputs}
    for record in records:
        original = by_id.get(record["original_run_id"])
        require(original is not None and original["raw_status"] == "FAIL"
                and original["log_url"] == record["original_log_url"]
                and all(original.get(key) == record.get(key) for key in ("suite_id", "test", "seed", "variant", "phase", "mutation")),
                "Reproduction does not bind one exact archived failure")
        reproduction_id = record["id"]
        require(reproduction_id not in by_id and reproduction_id not in wave_ids,
                "Reproduction identity collides with an original run or waveform")
        path = inside(root, record["waveform_url"])
        decoded = waveform(path, id=reproduction_id,
                           title=f"TRACE reproduction / {record.get('mutation') or record['test']} / seed {record['seed']}",
                           run_id=reproduction_id, url=record["waveform_url"],
                           uart_registers=record["suite_id"] != "apb_protocol")
        require(decoded["source"]["sha256"] == record["waveform_sha256"], "Reproduction VCD changed during decoding")
        if record["suite_id"] == "apb_protocol":
            completed = [event for event in decoded["apb_events"] if event["status"] in ("OK", "SLVERR")]
            stats = record["stats"]
            require(len(completed) == stats["completed"]
                    and all(sum(event["wait_cycles"] == wait for event in completed) == stats[f"wait{wait}"] for wait in (0, 1, 3, 7)),
                    "Reproduction VCD APB traffic differs from its independently assessed transcript")
        decoded["reproduction_of"] = record["original_run_id"]
        decoded["reproduction"] = dict(record)
        decoded["source"]["reproduction"] = True
        waves.append(decoded)
        wave_ids.add(reproduction_id)
    for entry in verified_inputs:
        require(entry["path"] not in input_paths or input_paths[entry["path"]] == entry,
                "Reproduction artifact conflicts with an archived input")
        if entry["path"] not in input_paths:
            inputs.append(entry)
            input_paths[entry["path"]] = entry
    return records


def subsystem_data(report_path: Path, output: Path, *, published: bool = False) -> tuple[list[dict], list[dict], list[dict]]:
    """Embed the new suite without altering measurements from published UART runs."""
    report_path = report_path.resolve()
    report = read_json(report_path)
    require(report.get("suite") == "subsystem" and report.get("rtl_variant") == "fixed",
            "Expected a fixed UART / RAM / MBIST subsystem report")
    require(report.get("status") in ("PASS", "FAIL") and bool(report.get("runs")),
            "Expected a completed subsystem regression with real runs")
    base = report_path.parent
    destination = output / "subsystem"
    if published:
        declared = {item["path"]: item for item in verify_bundle(base, base)}
    else:
        declared = None
        require(not destination.resolve().is_relative_to(base), "Dashboard evidence cannot overwrite its source runs")
        require(not (destination / "inputs.json").exists(), "Use a separate output directory for a local subsystem run")
    rows, waves, inputs = [], [], []
    archived = set()

    def archive(path: Path, relative: Path) -> Path:
        target = destination / relative
        checksum = digest(path)
        name = relative.as_posix()
        if declared is not None:
            require(name in declared and declared[name]["sha256"] == checksum,
                    f"Subsystem artifact is not in the verified manifest: {name}")
        if target.resolve() != path:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            require(digest(target) == checksum, f"Subsystem artifact changed during copy: {relative}")
        inputs.append({"path": href(target, output), "sha256": checksum, "bytes": target.stat().st_size})
        archived.add(name)
        return target

    report_url = href(archive(report_path, Path("report.json")), output)
    archive(inside(base, "source_snapshot.json"), Path("source_snapshot.json"))
    for run in report["runs"]:
        test, seed = run["test"], run["seed"]
        require(isinstance(test, str) and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", test) is not None
                and type(seed) is int and seed > 0, "Invalid subsystem run identity")
        directory = Path(f"{test}_seed_{seed}")
        run_id = f"subsystem:{test}:{seed}"
        require(all(row["id"] != run_id for row in rows), f"Duplicate subsystem run: {run_id}")
        log = inside(base, (directory / "simulation.log").as_posix())
        transcript = log.read_text(encoding="utf-8", errors="replace")
        outcome = classify_log(transcript, run["returncode"], run["timed_out"], SUITE_PASS_MARKERS["subsystem"])
        missing_artifact = (outcome.status == "PASS" and run["status"] == "FAIL"
                            and run["reason"].startswith("Missing requested artifact(s):"))
        require(outcome.status == run["status"] or missing_artifact, f"Subsystem run status does not match its log: {run_id}")
        row = {"id": run_id, "suite_id": "subsystem", "test": test, "seed": seed, "variant": "fixed",
               "phase": "regression", "raw_status": run["status"], "classification": run["status"],
               "expected": False, "metrics": {"errors": outcome.uvm_errors, "fatals": outcome.uvm_fatals,
                                              "duration_s": run["elapsed_seconds"]},
               "report_url": report_url, "log_url": href(archive(log, directory / "simulation.log"), output)}
        if outcome.status == "FAIL":
            row["failure_excerpt"] = failure_excerpt(transcript)
        if missing_artifact:
            row["failure_excerpt"] = [run["reason"]]
        if outcome.status == "PASS":
            summaries = re.findall(r"(?m)^\s*(?:#\s*)?UVM_INFO\b[^\r\n]*\[SUBSYSTEM_STATS\] ([^\r\n]+)", transcript)
            require(len(summaries) == 1, f"Missing unique subsystem monitor stats: {run_id}")
            stats = dict(re.findall(r"\b([a-z]\w*)=(\w+)", summaries[0]))
            require(stats.get("test") == test, f"Subsystem stats describe a different test: {run_id}")
            row["metrics"].update(apb_completed=int(stats["apb_completed"]), apb_reads=int(stats["reads"]),
                                  apb_writes=int(stats["writes"]), max_wait=int(int(stats["wait1"]) > 0))
            row["diagnostic_excerpt"] = re.findall(r"(?m)^\s*(?:#\s*)?UVM_INFO\b[^\r\n]*\[SUBSYSTEM_FAULT_CHECK\][^\r\n]*", transcript)
        rows.append(row)
        if run.get("waveform_file"):
            relative = directory / "waves.vcd"
            path = archive(inside(base, relative.as_posix()), relative)
            decoded = waveform(path, id=run_id, title=f"RAM / MBIST · {test} · seed {seed}",
                               run_id=run_id, url=href(path, output), uart_registers=False, subsystem=True)
            if outcome.status == "PASS":
                apb = [event for event in decoded["apb_events"] if event["status"] in ("OK", "SLVERR")]
                require(len(apb) == int(stats["apb_completed"]) and
                        sum(event["wait_cycles"] == 1 for event in apb) == int(stats["wait1"]),
                        f"Subsystem APB monitor and VCD disagree: {run_id}")
                mbist = decoded["mbist_runs"]
                require(len(mbist) == int(stats["mbist_starts"]) and
                        all(event["march_sequence_matches"] for event in mbist),
                        f"MBIST native requests disagree with the verification plan: {run_id}")
                for status, key in (("PASS", "mbist_passes"), ("FAIL", "mbist_faults"), ("RESET_ABORT", "reset_aborts")):
                    require(sum(event["status"] == status for event in mbist) == int(stats[key]),
                            f"MBIST terminal status differs between the log and VCD: {run_id}")
            waves.append(decoded)
    if declared is not None:
        for name in sorted(declared.keys() - archived):
            archive(inside(base, name), Path(name))
        if destination.resolve() != base:
            shutil.copyfile(base / "inputs.json", destination / "inputs.json")
    return rows, waves, inputs


def build(root: Path, output: Path, template: Path, version: str, repository: str, commit: str | None = None,
          subsystem_report: Path | None = None, cdc_report: Path | None = None, *,
          rx_augmentation_commit: str | None = None, rx_stress_commit: str | None = None,
          rx_tolerance_commit: str | None = None) -> dict:
    root, output = root.resolve(), output.resolve()
    ref = commit or "main"
    # Preserve legacy repository/ref handling. New drilldown links must name a
    # repository and immutable commit; named/omitted refs still retain metrics.
    valid_repository = bool(re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*", repository))
    code_anchor = valid_repository and bool(re.fullmatch(r"[a-fA-F0-9]{40}", commit or ""))
    inputs = []
    for folder in ("release", "features", "protocol"):
        inputs.extend(verify_bundle(root / folder, root))
    rows, coverage, waves, tools = core_data(root / "release", root)
    rows.extend(control_data(root / "features", root))
    protocol, protocol_waves = protocol_data(root / "protocol", root)
    rows.extend(protocol)
    waves.extend(protocol_waves)
    require(len({r["id"] for r in rows}) == len(rows), "Duplicate dashboard row identity")
    append_recovered_waveforms(root / "release", root, rows, waves, inputs)
    reproductions = append_reproductions(root, rows, waves, inputs)
    annotate_failures(root, rows, waves)
    source_url = lambda path: f"https://github.com/{repository}/blob/{ref}/{path}"
    for record in coverage:
        for file in record.get("code_files", []):
            if code_anchor:
                file["source_url"] = source_url(file["source_path"])
            else:
                file.pop("source_url", None)
        for gap in record["gaps"]:
            if gap.get("source_path"):
                gap["source_url"] = source_url(gap["source_path"]) + ("#L" + str(gap["source_line"]) if gap.get("source_line") else "")
    now = datetime.now(timezone.utc).isoformat()
    data = {"schema_version": 1,
            "project": {"title": "APB UART Verification Workbench", "version": version, "source_url": f"https://github.com/{repository}",
                        "commit": commit, "generated_utc": now, "toolchain": tools,
                        "source_note": "数据来自已归档日志、原生覆盖数据库与 VCD。UART、独立 APB 协议资格验证及故障控制分别计量；原始 FAIL 不改判。"},
            "headline": {"suite_ids": ["uart_core", "uart_ral"], "variant": "fixed"},
            "suites": [{"id": "uart_core", "title": "UART 核心回归", "kind": "uart", "scope": "15 测试 × 3 seeds × 两套 RTL", "note": "修复版与原版分别报告。"},
                       {"id": "uart_ral", "title": "UART RAL", "kind": "uart", "scope": "四寄存器；三个 seed", "note": "不把专项稀疏覆盖与核心合并。"},
                       {"id": "fault_control", "title": "检查器负向对照", "kind": "control", "scope": "4 次故障 + 6 次正常控制", "note": "DETECTED 表示指定 checker 触发，原始运行仍 FAIL。"},
                       {"id": "apb_protocol", "title": "独立 APB 代理资格验证", "kind": "protocol", "scope": "9 正向 + 3 超时负向 + 3 恢复控制", "note": "使用自建等待从设备；不代表 UART DUT 产生等待状态。"}],
            "runs": rows, "coverage": coverage, "waveforms": waves, "architecture": architecture(source_url), "defects": defects(rows, source_url),
             "reproductions": reproductions,
            "inputs": inputs,
            "limitations": ["Verilator 动态结果不能代替四态 / X 传播签核。", "UART DUT 的 PREADY 恒为 1；等待状态、超时和取消在独立 APB 测试从设备中验证。",
                            "协议资格验证覆盖选定的 0/1/3/7 等待、复位和超时场景，不宣称穷举所有仲裁与时序组合。",
                            "不包含完整 16550 兼容、任意波特率失配、传输中配置热切换、活跃 TX 清 FIFO或持续 RX 超载。"]}
    extra_plan = []
    bundled_subsystem = subsystem_report is None and (root / "subsystem" / "inputs.json").is_file()
    if subsystem_report is not None or bundled_subsystem:
        report = root / "subsystem" / "report.json" if bundled_subsystem else subsystem_report
        subsystem_rows, subsystem_waves, subsystem_inputs = subsystem_data(report, output, published=bundled_subsystem)
        rows.extend(subsystem_rows)
        waves.extend(subsystem_waves)
        inputs.extend(subsystem_inputs)
        data["suites"].append({"id": "subsystem", "title": "APB 外设子系统 · RAM / MBIST", "kind": "protocol",
                               "scope": "独立 UVM 回归", "note": "故障用例检查首错诊断及恢复。历史 UART 回归单独统计。"})
        data["project"]["source_note"] += " RAM / MBIST 子系统结果以独立回归报告和源码快照为准。"
        extra_plan = read_json(template / "subsystem-verification-plan.json")["groups"]
    bundled_cdc = cdc_report is None and (root / "cdc" / "inputs.json").is_file()
    if cdc_report is not None or bundled_cdc:
        report = root / "cdc" / "report.json" if bundled_cdc else cdc_report
        cdc_rows, cdc_waves, cdc_inputs = cdc_data(report, output, published=bundled_cdc)
        rows.extend(cdc_rows)
        waves.extend(cdc_waves)
        inputs.extend(cdc_inputs)
        data["suites"].append({"id": "apb_cdc", "title": "双时钟 APB", "kind": "protocol",
                               "scope": "Icarus Verilog · 4 组时钟配置", "note": "覆盖传输、从端错误响应与停钟复位恢复。"})
        extra_plan.extend(read_json(template / "cdc-verification-plan.json")["groups"])
    campaigns = (
        ("rx_augmentation", RX_AUGMENTATION_SUITE, RX_AUGMENTATION_TESTS, "rx_coverage_comparison", 45,
         "UART RX 扩展", "短低脉冲与持续过载 · 两类场景各三个 seed", rx_augmentation_commit),
        ("rx_stress", RX_STRESS_SUITE, RX_STRESS_TESTS, "rx_stress_comparison", 51,
         "UART RX 压力", "起始位宽度 × 相位与并发 APB 排空 · 每类三个 seed", rx_stress_commit),
        ("rx_tolerance", RX_TOLERANCE_SUITE, RX_TOLERANCE_TESTS, "rx_tolerance_comparison", 57,
         "UART RX 波特率扫点", "独立发送波特率 × 起始相位 · 三个 seed", rx_tolerance_commit),
    )
    previous_rx = None
    has_rx_campaign = False
    for directory, suite_id, tests, comparison_key, baseline_size, title, scope, revision in campaigns:
        campaign_base = root / directory
        if not (campaign_base / "inputs.json").is_file():
            continue
        if suite_id == RX_AUGMENTATION_SUITE:
            baseline_run = next((row for row in rows if row["suite_id"] == "uart_core" and row["variant"] == "fixed"), None)
            if baseline_run is not None:
                previous_rx = {"profile_id": "uart_core:fixed", "report_url": baseline_run["report_url"], "runs": 45}
        require(previous_rx is not None and previous_rx.get("runs") == baseline_size and
                any(profile["id"] == previous_rx["profile_id"] for profile in coverage),
                f"{directory} requires the preceding archived RX matrix and native coverage")
        added_rows, added_coverage, added_waves, added_inputs, comparison = rx_campaign_data(
            campaign_base, root, baseline_profile_id=previous_rx["profile_id"], baseline_report_url=previous_rx["report_url"],
            baseline_size=baseline_size, suite_id=suite_id, added_tests=tests)
        if revision is not None:
            require(valid_repository and re.fullmatch(r"[a-fA-F0-9]{40}", revision) is not None,
                    f"{directory} source links require a repository and a full commit SHA")
            rx_repo = f"https://github.com/{repository}"
            rx_source = f"{rx_repo}/blob/{revision}"
            comparison["expanded"]["source_url"] = f"{rx_repo}/commit/{revision}"
            for row in added_rows:
                row["source_url"] = f"{rx_source}/tb/test/{row['test']}.sv"
            for file in added_coverage.get("code_files", []):
                file["source_url"] = f"{rx_source}/{file['source_path']}"
            for gap in added_coverage["gaps"]:
                if gap.get("source_path"):
                    line = f"#L{gap['source_line']}" if gap.get("source_line") else ""
                    gap["source_url"] = f"{rx_source}/{gap['source_path']}{line}"
        rows.extend(added_rows)
        coverage.append(added_coverage)
        waves.extend(added_waves)
        inputs.extend(added_inputs)
        data[comparison_key] = comparison
        previous_rx = comparison["expanded"]
        has_rx_campaign = True
        note = ("回归表列出六次新增执行；覆盖报告包含完整扩展矩阵。" if len(added_rows) == 6 else
                f"回归表列出 {len(added_rows)} 次新增执行，覆盖报告包含完整扩展矩阵。")
        data["suites"].append({"id": suite_id, "title": title, "kind": "uart", "scope": scope, "note": note})
        extra_plan.extend(read_json(template / (directory.replace("_", "-") + "-verification-plan.json"))["groups"])
        if output != root:
            shutil.copytree(campaign_base, output / directory, dirs_exist_ok=True)
    formal_base = root / "rx_formal"
    bundled_rx_formal = (formal_base / "inputs.json").is_file()
    if bundled_rx_formal:
        data["rx_formal"], formal_inputs = rx_formal_data(formal_base, root)
        inputs.extend(formal_inputs)
        if output != root:
            shutil.copytree(formal_base, output / "rx_formal", dirs_exist_ok=True)
    performance_base = root / "rx_performance"
    bundled_rx_performance = (performance_base / "inputs.json").is_file()
    if bundled_rx_performance:
        data["rx_performance"], performance_inputs = rx_performance_data(performance_base, root)
        inputs.extend(performance_inputs)
        if output != root:
            shutil.copytree(performance_base, output / "rx_performance", dirs_exist_ok=True)
    frontend_base = root / "frontend"
    if (frontend_base / "inputs.json").is_file():
        checks, frontend_waves, frontend_inputs = frontend_data(frontend_base, root)
        data["frontend_checks"] = checks
        waves.extend(frontend_waves)
        inputs.extend(frontend_inputs)
        if output != root:
            shutil.copytree(frontend_base, output / "frontend", dirs_exist_ok=True)
    hold_base = root / "frontend_hold"
    if (hold_base / "inputs.json").is_file():
        require("frontend_checks" in data, "Hold comparison requires the verified frontend baseline")
        comparison, fixed_waves, hold_inputs = hold_data(hold_base, root, frontend_base)
        data["frontend_comparison"] = comparison
        waves.extend(fixed_waves)
        inputs.extend(hold_inputs)
        if output != root:
            shutil.copytree(hold_base, output / "frontend_hold", dirs_exist_ok=True)
    if output != root and (subsystem_report is not None or bundled_subsystem or cdc_report is not None
                           or bundled_cdc or has_rx_campaign or bundled_rx_formal or bundled_rx_performance or "frontend_checks" in data):
        # Supply every historical artifact referenced by the combined view.
        for directory in ("release", "features", "protocol", "reproductions", "ci"):
            if (root / directory).is_dir():
                shutil.copytree(root / directory, output / directory, dirs_exist_ok=True)
    plan_path = template / "verification-plan.json"
    if plan_path.exists():
        require(plan_path.is_file(), "Verification plan mapping must be a file")
        plan = read_json(plan_path)
        plan["groups"].extend(extra_plan)
        data["verification_plan"] = bind_verification_plan(plan, rows)
    write_dashboard(output, template, data)
    return data


def write_dashboard(output: Path, template: Path, data: dict) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "assets").mkdir(exist_ok=True)
    (output / "data").mkdir(exist_ok=True)
    portable = data.get("mode") == "portable"
    if portable:
        title = escape(data["project"]["title"], quote=True)
        shell = (template / "index.html").read_text(encoding="utf-8")
        shell = shell.replace("APB UART verification workbench: recorded regressions, coverage, waveform inspection and source-linked design evidence.",
                              "Verification plan, recorded test runs and evidence.")
        shell = shell.replace("波形与总线", "波形")
        shell = re.sub(r'^  <script src="assets/(?:vendor/echarts.min|chart-view)\.js" defer></script>\n', "", shell, flags=re.MULTILINE)
        shell = re.sub(r'<noscript>.*?</noscript>', '<noscript><div class="noscript">请启用 JavaScript 查看验证结果和证据。</div></noscript>', shell)
        shell = shell.replace("请保留同版本证据包的目录结构。", "请保留生成目录的结构。")
        shell = shell.replace("原始 FAIL 保留；DETECTED 只表示指定负向控制被检查器发现。", "状态来自导入的运行记录。")
        shell = shell.replace("APB UART", title)
        (output / "index.html").write_text(shell, encoding="utf-8", newline="\n")
    else:
        shutil.copyfile(template / "index.html", output / "index.html")
    for name in ("app.js", "styles.css"):
        shutil.copyfile(template / name, output / "assets" / name)
    chart_view = template / "chart-view.js"
    if not portable and chart_view.is_file():
        shutil.copyfile(chart_view, output / "assets" / chart_view.name)
        shutil.copytree(template / "vendor", output / "assets" / "vendor", dirs_exist_ok=True)
    serialized = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e")
    (output / "data/dashboard.js").write_text("window.UART_DASHBOARD=" + serialized + ";\n", encoding="utf-8", newline="\n")
    (output / "data/dashboard.json").write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-root", type=Path, default=ROOT / "docs")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--template", type=Path, default=ROOT / "web/dashboard")
    parser.add_argument("--version", default="1.2.0")
    parser.add_argument("--repository", default="jiangzheyi1234-star/apb-uart-uvm")
    parser.add_argument("--commit", help="Optional source commit associated with this report")
    parser.add_argument("--subsystem-report", type=Path, help="Optional real subsystem report.json for the combined local workbench")
    parser.add_argument("--cdc-report", type=Path, help="Optional real dual-clock report.json with four raw VCDs")
    parser.add_argument("--rx-augmentation-commit", help="Full source commit SHA for the expanded RX evidence")
    parser.add_argument("--rx-stress-commit", help="Full source commit SHA for the RX phase and concurrency evidence")
    parser.add_argument("--rx-tolerance-commit", help="Full source commit SHA for the independent-baud RX evidence")
    args = parser.parse_args()
    try:
        output = args.out or (ROOT / "results" / "subsystem_workbench" if args.subsystem_report else
                              ROOT / "results" / "cdc_workbench" if args.cdc_report else ROOT / "docs")
        data = build(args.evidence_root, output, args.template, args.version, args.repository, args.commit,
                     args.subsystem_report, args.cdc_report, rx_augmentation_commit=args.rx_augmentation_commit,
                     rx_stress_commit=args.rx_stress_commit, rx_tolerance_commit=args.rx_tolerance_commit)
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"DASHBOARD_ERROR: {error}", file=sys.stderr)
        return 1
    trace_files = {wave["source"]["url"] for wave in data["waveforms"]}
    print(f"DASHBOARD_BUILT: {len(data['runs'])} measured runs; {len(data['waveforms'])} waveform views "
          f"from {len(trace_files)} VCDs; {len(data['inputs'])} hash-checked inputs")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
