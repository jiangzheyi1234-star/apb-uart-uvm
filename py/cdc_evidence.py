"""Archive and audit the dual-clock peripheral regression for the workbench."""

from bisect import bisect_right
import json
from pathlib import Path
import re
import shutil

from frontend_evidence import digest, read, relative_file, require
from run_cdc_regression import CLOCKS_NS, FILELIST, ROOT
from waveform_data import apb_transactions, read_interface_vcd


TOP = "tb_apb_peripheral_cdc."
SOURCE = {name: port for name, port in zip(
    ("clk", "rst_n", "psel", "penable", "pready", "pwrite", "paddr", "pwdata", "prdata", "pslverr"),
    ("PCLK", "PRESETN", "PSEL", "PENABLE", "PREADY", "PWRITE", "PADDR", "PWDATA", "PRDATA", "PSLVERR"))}
TARGET = {**{name: "dut.peripheral_" + name for name in SOURCE if name not in ("clk", "rst_n")},
          "clk": "PERIPH_CLK", "rst_n": "dut.peripheral_reset_n"}
VISIBLE = {
    "RSTN": "共同复位 RSTN",
    "PRESETN": "主机复位 PRESETN",
    "dut.peripheral_reset_n": "外设复位",
    "PCLK": "主机时钟 PCLK",
    "PERIPH_CLK": "外设时钟 PERIPH_CLK",
    "dst_clock_enabled": "外设时钟使能",
    "dut.peripheral_psel": "外设 PSEL",
    "dut.peripheral_penable": "外设 PENABLE",
    "PREADY": "主机 PREADY",
    "PSEL": "主机 PSEL",
    "PENABLE": "主机 PENABLE",
    "PADDR": "主机 PADDR",
    "dut.peripheral_pready": "外设 PREADY",
    "dut.bridge_i.req_toggle": "请求翻转位",
    "dut.bridge_i.ack_toggle": "确认翻转位",
}
PRIVATE_PATH = re.compile(r"(?i)(?:[a-z]:[\\/]|[\\\\]{2}[^\s]|/(?:mnt|home|Users|workspace|tmp)/|file://)")


def read_transcript(path: Path) -> str:
    transcript = path.read_text(encoding="utf-8")
    require(not PRIVATE_PATH.search(transcript), "CDC log contains a machine-local path")
    return transcript


def transitions(signal, before: str, after: str) -> list[float]:
    events = signal["events"]
    return [t for (_, prior), (t, value) in zip(events, events[1:]) if prior == before and value == after]


def reset_waveform(path: Path, run: dict, stats: dict, run_id: str) -> dict:
    ports = list(dict.fromkeys((*VISIBLE, *SOURCE.values(), *TARGET.values())))
    trace = read_interface_vcd(path, signal_names=[TOP + name for name in ports])
    signals = {name: trace["signals"][TOP + name] for name in ports}
    sides = []
    for label, bus in (("source", SOURCE), ("target", TARGET)):
        events = apb_transactions({"apb." + name: signals[port] for name, port in bus.items()})
        completed = [event for event in events if event["status"] in ("OK", "SLVERR")]
        resets = [event for event in events if event["status"] == "RESET_ABORT"]
        require(len(completed) == stats[label + "_completed"] and len(resets) == stats["aborted"]
                and sum(event["status"] == "SLVERR" for event in completed) == stats["errors"],
                f"CDC log / VCD transaction counts differ for the {label} bus")
        sides.append((resets[0], completed))

    paused, = transitions(signals["dst_clock_enabled"], "1", "0")
    resumed, = transitions(signals["dst_clock_enabled"], "0", "1")
    asserted, = transitions(signals["RSTN"], "1", "0")
    deasserted, = [time for time in transitions(signals["RSTN"], "0", "1") if time > asserted]
    released = []
    for label, bus in (("source", SOURCE), ("target", TARGET)):
        local = signals[bus["rst_n"]]
        require(asserted in transitions(local, "1", "0"), f"Missing asynchronous {label} reset assertion")
        local_release, = [time for time in transitions(local, "0", "1") if time > asserted]
        edges = [time for time in transitions(signals[bus["clk"]], "0", "1") if time > deasserted]
        require(len(edges) >= 2 and edges[1] == local_release, f"Unexpected {label} reset release latency")
        released.append(local_release)
    aborted, completed = sides[0]
    first_recovered, *_ = [event for event in completed if event["start"] > resumed]
    require(aborted["start"] < paused < asserted == aborted["end"] == sides[1][0]["end"]
            < deasserted < released[0] < resumed < released[1] < first_recovered["end"],
            "CDC reset sequence differs from the verified test")
    margin = max(run["source_period_ns"], run["target_period_ns"])
    start = max(0, aborted["start"] - margin)
    end = min(trace["range"][1], first_recovered["end"] + margin)
    selected = []
    for name, label in VISIBLE.items():
        signal = signals[name]
        marks = signal["events"]
        times = [item[0] for item in marks]
        first = max(0, bisect_right(times, start) - 1)
        selected.append({"id": name, "label": label, "width": signal["width"],
                         "events": marks[first:bisect_right(times, end)]})
    return {
        "id": run_id, "run_id": run_id, "kind": "generic", "unit": "ns",
        "title": f"双时钟 APB 复位 · {run['source_period_ns']} / {run['target_period_ns']} ns",
        "range": [start, end], "default_window": [start, end], "signals": selected,
        "source": {"url": f"cdc/{run['waveform']}", "sha256": trace["sha256"],
                   "note": f"复位窗口来自同次 VCD。外设停钟 {paused:g} ns，复位断言 {asserted:g} ns。"
                           f"主机在 {released[0]:g} ns 释放复位，外设在 {released[1]:g} ns 释放复位。"
                           "原始 VCD 保留全程。"},
    }


def cdc_data(report_path: Path, output: Path, *, published: bool) -> tuple[list, list, list]:
    """Return audited rows and reset traces and copy only their public evidence."""
    report_path = report_path.resolve()
    report = read(report_path)
    base, destination = report_path.parent, output.resolve() / "cdc"
    clocks = {name: (2 * src, 2 * dst, phase) for name, src, dst, phase in CLOCKS_NS}
    cases = report["runs"]
    require(len(cases) == len(clocks) == report["total"] == report["passed"]
            and {run["case"] for run in cases} == clocks.keys(), "Incomplete passing CDC clock matrix")
    expected_version = re.fullmatch(r"Icarus Verilog version [\w .()+-]+", report["simulator"])
    require(bool(expected_version), "Unexpected CDC simulator identification")
    archive_files = {}
    rows, waves = [], []
    report_input_sha = digest(report_path)
    require(bool(report["inputs"]) and all(re.fullmatch(r"[A-Za-z0-9_/]+\.(?:sv|f)", name)
            and re.fullmatch(r"[0-9a-f]{64}", value) for name, value in report["inputs"].items()),
            "CDC report has an invalid source identity")
    if not published:
        expected_inputs = {FILELIST.relative_to(ROOT).as_posix(), *FILELIST.read_text(encoding="ascii").splitlines()}
        require(report["inputs"].keys() == expected_inputs, "CDC report has an incomplete source identity")
        require(not destination.resolve().is_relative_to(base) and not (destination / "inputs.json").exists(),
                "Archive the local CDC report into a fresh destination")
        for name, checksum in report["inputs"].items():
            require(digest(relative_file(ROOT, name)) == checksum, f"CDC source digest differs: {name}")

    compile_name = "compile.txt" if published else "compile.log"
    require(report["compile_log"] == compile_name, "Unexpected CDC compile log path")
    compile_log = relative_file(base, compile_name)
    read_transcript(compile_log)
    archive_files["compile.txt"] = compile_log
    report["compile_log"] = "compile.txt"
    for run in cases:
        case = run["case"]
        source_period, target_period, phase = clocks[case]
        require((run["source_period_ns"], run["target_period_ns"], run["target_start_offset_ns"])
                == (source_period, target_period, phase), "Unexpected CDC clock values")
        expected_log = f"{case}/simulation.{('txt' if published else 'log')}"
        require(run["log"] == expected_log and run["waveform"] == f"{case}/waves.vcd",
                "Unexpected CDC run artifact path")
        log = relative_file(base, expected_log)
        transcript = read_transcript(log)
        marker, = re.findall(r"(?m)^APB_CDC_TEST_PASS(?: [a-z_]+=[0-9]+)+$", transcript)
        require(run["returncode"] == 0 and run["status"] == "PASS" and run["pass_detail"] == marker
                and not re.search(r"(?m)^(?:FATAL|ERROR):", transcript), f"CDC pass evidence disagrees: {case}")
        stats = {name: int(value) for name, value in re.findall(r"([a-z_]+)=(\d+)", marker)}
        require((2 * stats["src_half_ns"], 2 * stats["dst_half_ns"], stats["phase_ns"])
                == (source_period, target_period, phase)
                and stats["source_completed"] == stats["target_completed"]
                and stats["target_setups"] == stats["target_completed"] + stats["aborted"]
                and stats["aborted"] == stats["uart_loopback"] == stats["mbist_done"] == 1,
                f"CDC monitored results disagree: {case}")
        path = relative_file(base, run["waveform"])
        run_id = "apb_cdc:" + case
        waves.append(reset_waveform(path, run, stats, run_id))
        run["log"] = f"{case}/simulation.txt"
        archive_files.update({run["log"]: log, run["waveform"]: path})
        rows.append({"id": run_id, "test": case, "suite_id": "apb_cdc", "variant": "fixed", "phase": "regression",
                     "raw_status": "PASS", "classification": "PASS", "expected": False,
                     "clock_case": {"source_period_ns": source_period, "target_period_ns": target_period,
                                    "target_start_offset_ns": phase},
                     "metrics": {"apb_completed": stats["source_completed"], "reset_aborts": stats["aborted"],
                                 "apb_error_responses": stats["errors"]},
                     "log_url": f"cdc/{run['log']}", "report_url": "cdc/report.json",
                     "diagnostic_excerpt": [marker]})
    if published:
        archive_files["report.json"] = report_path
        declared = json.loads((base / "inputs.json").read_text(encoding="utf-8"))
    else:
        destination.mkdir(parents=True, exist_ok=True)
        report["source_report_sha256"] = report_input_sha
        target = destination / "report.json"
        target.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline="\n")
        archive_files["report.json"] = target
        declared = [{"bundled_path": name, "sha256": digest(path), "bytes": path.stat().st_size}
                    for name, path in sorted(archive_files.items())]
    observed = [{"bundled_path": name, "sha256": digest(path), "bytes": path.stat().st_size}
                for name, path in sorted(archive_files.items())]
    require(declared == observed, "CDC public bundle does not match its input manifest")
    for name, path in archive_files.items():
        target = destination / name
        require(target.resolve().is_relative_to(destination.resolve()), "CDC archive path escapes its destination")
        if target.resolve() != path:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            require(digest(target) == digest(path), f"CDC archive copy changed {name}")
    (destination / "inputs.json").write_text(json.dumps(declared, indent=2) + "\n", encoding="utf-8", newline="\n")
    return rows, waves, [{"path": f"cdc/{item['bundled_path']}", "sha256": item["sha256"], "bytes": item["bytes"]}
                        for item in declared]
