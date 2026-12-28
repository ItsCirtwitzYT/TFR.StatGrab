import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import time


def _run_cmd(args: list[str], timeout: float = 4.0) -> str:
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def _ps_json(script: str, timeout: float = 6.0) -> object:
    ps_exe = shutil.which("pwsh") or shutil.which("powershell")
    if not ps_exe:
        return None
    out = _run_cmd(
        [ps_exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
        timeout=timeout,
    )
    if not out:
        return None
    try:
        return json.loads(out)
    except Exception:
        return None


def sample_cpu() -> dict[str, float | None]:
    usage = None
    temp_c = None
    volt_v = None

    # 1. Try psutil if available
    try:
        import psutil  # type: ignore

        usage = float(psutil.cpu_percent(interval=None))
    except Exception:
        pass

    # 2. Windows CIM/WMI fallback for CPU load
    if usage is None and os.name == "nt":
        data = _ps_json(
            "Get-CimInstance Win32_Processor | Select-Object -First 1 LoadPercentage,CurrentVoltage | ConvertTo-Json -Compress"
        )
        if isinstance(data, dict):
            if data.get("LoadPercentage") is not None:
                usage = float(data["LoadPercentage"])
            cv = data.get("CurrentVoltage")
            if cv is not None:
                # SMBIOS CurrentVoltage is often tenths of a volt (or 0x80 + tenths)
                val = int(cv)
                volt_v = round((val & 0x7F) / 10.0, 3) if val else None

    # 3. Linux /proc/stat fallback
    if usage is None and Path("/proc/stat").exists():
        try:
            parts = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
            vals = [int(x) for x in parts]
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
            total = sum(vals)
            prev = getattr(sample_cpu, "_prev", None)
            sample_cpu._prev = (total, idle)
            if prev:
                dt = total - prev[0]
                di = idle - prev[1]
                usage = round((1.0 - (di / dt)) * 100.0, 2) if dt > 0 else 0.0
        except Exception:
            pass

    # 4. Best-effort hardware monitor sensors (LHM / OHM / lm-sensors)
    lhm = query_lhm_sensors()
    if lhm:
        if temp_c is None and lhm.get("cpu_temp_c") is not None:
            temp_c = lhm["cpu_temp_c"]
        if volt_v is None and lhm.get("cpu_volt_v") is not None:
            volt_v = lhm["cpu_volt_v"]

    if temp_c is None and os.name == "nt":
        thermal = _ps_json(
            "Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature -ErrorAction SilentlyContinue "
            "| Select-Object -First 1 CurrentTemperature | ConvertTo-Json -Compress"
        )
        if isinstance(thermal, dict) and thermal.get("CurrentTemperature"):
            temp_c = round((float(thermal["CurrentTemperature"]) / 10.0) - 273.15, 1)

    return {"usage_pct": usage, "temp_c": temp_c, "voltage_v": volt_v}


def sample_ram() -> dict[str, float | None]:
    usage_pct = None
    volt_v = None
    temp_c = None

    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        usage_pct = float(vm.percent)
    except Exception:
        pass

    if usage_pct is None and os.name == "nt":
        data = _ps_json(
            "$os = Get-CimInstance Win32_OperatingSystem; "
            "$used = $os.TotalVisibleMemorySize - $os.FreePhysicalMemory; "
            "[pscustomobject]@{ pct = [math]::Round(($used / $os.TotalVisibleMemorySize) * 100, 2) } | ConvertTo-Json -Compress"
        )
        if isinstance(data, dict) and data.get("pct") is not None:
            usage_pct = float(data["pct"])

    if os.name == "nt":
        mem_v = _ps_json(
            "Get-CimInstance Win32_PhysicalMemory -ErrorAction SilentlyContinue "
            "| Select-Object -First 1 ConfiguredVoltage | ConvertTo-Json -Compress"
        )
        if isinstance(mem_v, dict) and mem_v.get("ConfiguredVoltage"):
            volt_v = round(float(mem_v["ConfiguredVoltage"]) / 1000.0, 3)

    lhm = query_lhm_sensors()
    if lhm:
        if volt_v is None and lhm.get("ram_volt_v") is not None:
            volt_v = lhm["ram_volt_v"]
        if temp_c is None and lhm.get("ram_temp_c") is not None:
            temp_c = lhm["ram_temp_c"]

    return {"usage_pct": usage_pct, "temp_c": temp_c, "voltage_v": volt_v}


def sample_gpu() -> dict[str, float | None]:
    usage_pct = None
    temp_c = None
    volt_v = None

    # NVIDIA SMI (most accurate for usage, temp, and sometimes voltage)
    if shutil.which("nvidia-smi"):
        out = _run_cmd(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu,temperature.gpu,clocks.current.graphics",
                "--format=csv,noheader,nounits",
            ]
        )
        if out:
            line = out.splitlines()[0]
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 2:
                try:
                    usage_pct = float(parts[0])
                except ValueError:
                    pass
                try:
                    temp_c = float(parts[1])
                except ValueError:
                    pass

    lhm = query_lhm_sensors()
    if lhm:
        if usage_pct is None and lhm.get("gpu_usage_pct") is not None:
            usage_pct = lhm["gpu_usage_pct"]
        if temp_c is None and lhm.get("gpu_temp_c") is not None:
            temp_c = lhm["gpu_temp_c"]
        if volt_v is None and lhm.get("gpu_volt_v") is not None:
            volt_v = lhm["gpu_volt_v"]

    return {"usage_pct": usage_pct, "temp_c": temp_c, "voltage_v": volt_v}


def sample_disk() -> dict[str, float | None]:
    usage_pct = None
    temp_c = None
    volt_v = None

    try:
        import psutil  # type: ignore

        root = "C:\\" if os.name == "nt" else "/"
        usage_pct = float(psutil.disk_usage(root).percent)
    except Exception:
        pass

    if usage_pct is None and os.name == "nt":
        data = _ps_json(
            "$d = Get-CimInstance Win32_LogicalDisk -Filter \"DeviceID='C:'\"; "
            "if ($d -and $d.Size -gt 0) { "
            "[pscustomobject]@{ pct = [math]::Round((($d.Size - $d.FreeSpace) / $d.Size) * 100, 2) } | ConvertTo-Json -Compress }"
        )
        if isinstance(data, dict) and data.get("pct") is not None:
            usage_pct = float(data["pct"])

    if os.name == "nt":
        temp_data = _ps_json(
            "Get-CimInstance -Namespace root/microsoft/windows/storage -ClassName MSFT_StorageReliabilityCounter -ErrorAction SilentlyContinue "
            "| Where-Object { $_.Temperature -ne $null } "
            "| Measure-Object -Property Temperature -Average | Select-Object -ExpandProperty Average"
        )
        if temp_data:
            try:
                val = float(temp_data)
                if val > 0:
                    temp_c = round(val, 1)
            except ValueError:
                pass

    lhm = query_lhm_sensors()
    if lhm:
        if temp_c is None and lhm.get("disk_temp_c") is not None:
            temp_c = lhm["disk_temp_c"]
        if volt_v is None and lhm.get("disk_volt_v") is not None:
            volt_v = lhm["disk_volt_v"]

    return {"usage_pct": usage_pct, "temp_c": temp_c, "voltage_v": volt_v}


def query_lhm_sensors() -> dict[str, float] | None:
    """
    Best-effort read from LibreHardwareMonitor / OpenHardwareMonitor WMI namespaces
    if the user has one running locally (provides real VCore, rail voltages, temps).
    """
    now = time.monotonic()
    cache = getattr(query_lhm_sensors, "_cache", None)
    if cache and (now - cache[0]) < 1.0:
        return cache[1]

    if os.name != "nt":
        return None

    data = _ps_json(
        "$out = @{}; "
        "foreach ($ns in @('root/LibreHardwareMonitor', 'root/OpenHardwareMonitor')) { "
        "  $sensors = Get-CimInstance -Namespace $ns -ClassName Sensor -ErrorAction SilentlyContinue; "
        "  if ($sensors) { "
        "    foreach ($s in $sensors) { "
        "      $t = ($s.SensorType + ':' + $s.Name).ToLower(); "
        "      if ($t -like 'temperature:*cpu*' -and -not $out.cpu_temp_c) { $out.cpu_temp_c = [double]$s.Value } "
        "      if ($t -like 'voltage:*cpu*core*' -and -not $out.cpu_volt_v) { $out.cpu_volt_v = [double]$s.Value } "
        "      if ($t -like 'temperature:*gpu*' -and -not $out.gpu_temp_c) { $out.gpu_temp_c = [double]$s.Value } "
        "      if ($t -like 'load:*gpu*' -and -not $out.gpu_usage_pct) { $out.gpu_usage_pct = [double]$s.Value } "
        "      if ($t -like 'voltage:*gpu*' -and -not $out.gpu_volt_v) { $out.gpu_volt_v = [double]$s.Value } "
        "      if ($t -like 'temperature:*hdd*' -or $t -like 'temperature:*nvme*') { if (-not $out.disk_temp_c) { $out.disk_temp_c = [double]$s.Value } } "
        "      if ($t -like 'voltage:*memory*' -or $t -like 'voltage:*dimm*') { if (-not $out.ram_volt_v) { $out.ram_volt_v = [double]$s.Value } } "
        "    } "
        "    break; "
        "  } "
        "} "
        "$out | ConvertTo-Json -Compress",
        timeout=3.0,
    )
    result = data if isinstance(data, dict) and data else None
    query_lhm_sensors._cache = (now, result)
    return result


def take_snapshot() -> dict[str, dict[str, float | None]]:
    return {
        "RAM": sample_ram(),
        "CPU": sample_cpu(),
        "GPU": sample_gpu(),
        "Disk": sample_disk(),
    }


def _fmt(val: float | None, suffix: str) -> str:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return "N/A"
    return f"{val:.1f}{suffix}" if suffix != "V" else f"{val:.3f}{suffix}"


def print_table(title: str, snap: dict[str, dict[str, float | None]]) -> None:
    print(f"\n=== {title} ===")
    print(f"{'Part':<8} {'Usage':>10} {'Temp':>10} {'Voltage':>10}")
    print("-" * 42)
    for part in ("RAM", "CPU", "GPU", "Disk"):
        m = snap.get(part, {})
        print(
            f"{part:<8} "
            f"{_fmt(m.get('usage_pct'), '%'):>10} "
            f"{_fmt(m.get('temp_c'), 'C'):>10} "
            f"{_fmt(m.get('voltage_v'), 'V'):>10}"
        )


def compute_averages(samples: list[dict[str, dict[str, float | None]]]) -> dict[str, dict[str, float | None]]:
    buckets: dict[str, dict[str, list[float]]] = {
        part: defaultdict(list) for part in ("RAM", "CPU", "GPU", "Disk")
    }
    for snap in samples:
        for part, metrics in snap.items():
            for metric_name, val in metrics.items():
                if val is not None:
                    buckets[part][metric_name].append(float(val))

    avg: dict[str, dict[str, float | None]] = {}
    for part, metrics in buckets.items():
        avg[part] = {
            metric_name: (round(sum(vals) / len(vals), 2) if vals else None)
            for metric_name, vals in (
                ("usage_pct", metrics["usage_pct"]),
                ("temp_c", metrics["temp_c"]),
                ("voltage_v", metrics["voltage_v"]),
            )
        }
    return avg


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="statgrab",
        description="StatGrab (NanoCorp) — CMD OCCT-style telemetry for RAM, CPU, GPU, and Disk.",
    )
    parser.add_argument(
        "--mode",
        choices=["current", "avg", "both"],
        default="both",
        help="Scan mode: current snapshot, averaged window, or both (default: both)",
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=600.0,
        help="Averaging duration in seconds after command starts (default: 600 = 10 minutes)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Sampling interval in seconds during averaging (default: 2.0)",
    )
    parser.add_argument(
        "--json",
        dest="json_out",
        help="Optional path to write JSON results",
    )
    args = parser.parse_args()

    started_at = datetime.now(timezone.utc).isoformat()
    result: dict[str, object] = {
        "app": "NanoCorp.StatGrab",
        "started_at": started_at,
        "mode": args.mode,
        "duration_sec": args.duration,
        "interval_sec": args.interval,
        "host": platform.node(),
    }

    current_snap = None
    if args.mode in ("current", "both"):
        current_snap = take_snapshot()
        result["current"] = current_snap
        print_table("Current Snapshot", current_snap)

    if args.mode in ("avg", "both"):
        duration = max(0.0, args.duration)
        interval = max(0.2, args.interval)
        samples: list[dict[str, dict[str, float | None]]] = []

        if current_snap is not None and args.mode == "both":
            samples.append(current_snap)

        deadline = time.monotonic() + duration
        sample_count = len(samples)
        if duration > 0:
            print(f"\nCollecting average over {duration:.0f}s (every {interval:.1f}s)... Press Ctrl+C to stop early.")
        try:
            while time.monotonic() < deadline:
                sleep_for = min(interval, max(0.0, deadline - time.monotonic()))
                if sleep_for > 0:
                    time.sleep(sleep_for)
                snap = take_snapshot()
                samples.append(snap)
                sample_count += 1
                if sample_count % 15 == 0:
                    print(f"  samples collected: {sample_count}")
        except KeyboardInterrupt:
            print("\nStopped early; computing average from collected samples.")

        if not samples:
            samples.append(take_snapshot())

        avg_snap = compute_averages(samples)
        result["samples"] = len(samples)
        result["average"] = avg_snap
        print_table(f"Average ({len(samples)} samples)", avg_snap)

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"\nSaved JSON report to {out_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
