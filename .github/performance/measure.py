#!/usr/bin/env python3
"""Measures the machine a job runs on: its size, where it is hosted, the CPU
clock it really runs at, disk and download speed, in about 20 seconds.

Usage: measure.py <machine|clock|disk|download|summary>

Each group merges its figures into one JSON file, so a failing group keeps the
others; `summary` writes the job's table. Placement probes read only location
and size fields, never credentials.
"""
import argparse
import json
import os
import pathlib
import shutil
import socket
import statistics
import subprocess
import sys
import threading
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
TEMP = pathlib.Path(os.environ.get("RUNNER_TEMP") or "/tmp")
RESULTS = TEMP / "results.json"
WORKSPACE = pathlib.Path(os.environ.get("GITHUB_WORKSPACE") or os.getcwd())
CGROUP_ROOT = pathlib.Path("/sys/fs/cgroup")
LINK_LOCAL = "169.254.169.254"


def sh(command, timeout=60, check=True, **kwargs):
    print("+", " ".join(command), flush=True)
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout, **kwargs)
    sys.stdout.write(result.stdout[-4000:])
    sys.stderr.write(result.stderr[-2000:])
    if check and result.returncode != 0:
        raise RuntimeError(f"exit {result.returncode}: {' '.join(command)}")
    return result.stdout


def quiet(command, timeout=5):
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def read(path):
    try:
        return pathlib.Path(path).read_text().strip()
    except OSError:
        return None


def gib(kib):
    return round(kib / 1048576, 2) if kib is not None else None


def compile_program(name):
    binary = TEMP / name
    sh(["gcc", "-O2", "-pthread", "-o", str(binary), str(HERE / f"{name}.c")])
    return binary


# ── Machine: size and placement ──────────────────────────────────────────


def meminfo():
    values = {}
    for line in (read("/proc/meminfo") or "").splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[name] = int(parts[0])
    return values


def proc_status(field):
    for line in (read("/proc/self/status") or "").splitlines():
        if line.startswith(f"{field}:"):
            return line.split(":", 1)[1].strip()
    return None


def cgroup_limits():
    """CPU and memory limits on the job's cgroup or any ancestor, nearest first."""
    relative = ""
    for line in (read("/proc/self/cgroup") or "").splitlines():
        if line.startswith("0::"):
            relative = line[3:]
    limits = {}
    path = CGROUP_ROOT / relative.lstrip("/")
    while True:
        for name in ("cpu.max", "memory.max"):
            value = read(path / name)
            if name not in limits and value and not value.startswith("max"):
                limits[name] = {"value": value, "cgroup": "/" + str(path.relative_to(CGROUP_ROOT)).lstrip(".")}
        if path == CGROUP_ROOT or CGROUP_ROOT not in path.parents:
            break
        path = path.parent
    return limits


def lscpu():
    """lscpu's fields by name; newer util-linux nests them, older lists them flat."""
    fields = {}

    def collect(entries):
        for entry in entries:
            fields.setdefault(entry["field"].rstrip(":"), entry.get("data"))
            collect(entry.get("children", []))

    raw = quiet(["lscpu", "-J"])
    if raw:
        collect(json.loads(raw).get("lscpu", []))
    return fields


def reported_mhz():
    for line in (read("/proc/cpuinfo") or "").splitlines():
        if line.startswith("cpu MHz"):
            return float(line.split(":", 1)[1])
    return None


def workspace_disk():
    usage = shutil.disk_usage(WORKSPACE)
    found = quiet(["findmnt", "-J", "-T", str(WORKSPACE), "-o", "SOURCE,FSTYPE,TARGET"])
    mount = json.loads(found)["filesystems"][0] if found else {}
    return {
        "sizeGiB": round(usage.total / 2**30, 1),
        "freeGiB": round(usage.free / 2**30, 1),
        "source": mount.get("source"),
        "fstype": mount.get("fstype"),
        "mountpoint": mount.get("target"),
    }


def block_devices():
    raw = quiet(["lsblk", "-J", "-d", "-b", "-o", "NAME,TYPE,SIZE,MODEL,ROTA,TRAN"])
    if not raw:
        return None
    return [
        {
            "name": device.get("name"),
            "sizeGiB": round(int(device["size"]) / 2**30, 1) if device.get("size") else None,
            "model": (device.get("model") or "").strip() or None,
            "rotational": device.get("rota") in (True, "1", 1),
            "transport": device.get("tran"),
        }
        for device in json.loads(raw).get("blockdevices", [])
        if device.get("type") == "disk"
    ]


def fetch(url, headers=None, method="GET", timeout=0.5):
    try:
        request = urllib.request.Request(url, headers=headers or {}, method=method)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode().strip()
    except Exception:  # best effort: an absent service is the common answer
        return None


def link_local_answers():
    try:
        with socket.create_connection((LINK_LOCAL, 80), timeout=0.3):
            return True
    except OSError:
        return False


def cloud_metadata():
    """Instance size and location from whichever cloud's metadata service answers."""
    if not link_local_answers():
        return None
    base = f"http://{LINK_LOCAL}"
    token = fetch(f"{base}/latest/api/token", {"X-aws-ec2-metadata-token-ttl-seconds": "60"}, "PUT")
    if token:
        def aws(path):
            return fetch(f"{base}/latest/meta-data/{path}", {"X-aws-ec2-metadata-token": token})
        return {
            "cloud": "aws",
            "instanceType": aws("instance-type"),
            "region": aws("placement/region"),
            "availabilityZone": aws("placement/availability-zone"),
            "lifecycle": aws("instance-life-cycle"),
        }
    google = f"{base}/computeMetadata/v1/instance"
    zone = fetch(f"{google}/zone", {"Metadata-Flavor": "Google"})
    if zone:
        machine_type = fetch(f"{google}/machine-type", {"Metadata-Flavor": "Google"}) or ""
        return {"cloud": "gcp", "instanceType": machine_type.rsplit("/", 1)[-1], "zone": zone.rsplit("/", 1)[-1]}
    azure = f"{base}/metadata/instance/compute"
    location = fetch(f"{azure}/location?api-version=2021-02-01&format=text", {"Metadata": "true"})
    if location:
        size = fetch(f"{azure}/vmSize?api-version=2021-02-01&format=text", {"Metadata": "true"})
        return {"cloud": "azure", "instanceType": size, "region": location}
    hetzner = fetch(f"{base}/hetzner/v1/metadata/region")
    if hetzner:
        return {"cloud": "hetzner-cloud", "region": hetzner,
                "zone": fetch(f"{base}/hetzner/v1/metadata/availability-zone")}
    digitalocean = fetch(f"{base}/metadata/v1/region")
    if digitalocean:
        return {"cloud": "digitalocean", "region": digitalocean}
    oracle = f"{base}/opc/v2/instance"
    region = fetch(f"{oracle}/region", {"Authorization": "Bearer Oracle"})
    if region:
        return {"cloud": "oracle", "region": region,
                "instanceType": fetch(f"{oracle}/shape", {"Authorization": "Bearer Oracle"})}
    return {"cloud": f"unknown service answers on {LINK_LOCAL}"}


def network():
    raw = fetch("https://ipinfo.io/json", timeout=3)
    if not raw:
        return None
    data = json.loads(raw)
    return {key: data.get(key) for key in ("org", "hostname", "city", "region", "country")}


def os_name():
    for line in (read("/etc/os-release") or "").splitlines():
        if line.startswith("PRETTY_NAME="):
            return line.split("=", 1)[1].strip('"')
    return None


def cpu_times():
    return [int(field) for field in (read("/proc/stat") or "").splitlines()[0].split()[1:]]


def group_machine():
    cpu = lscpu()
    memory = meminfo()
    uptime = read("/proc/uptime")
    return {
        "machine": {
            "cpuModel": cpu.get("Model name"),
            "logicalCpus": os.cpu_count(),
            "usableCpus": len(os.sched_getaffinity(0)),
            "onlineCpus": read("/sys/devices/system/cpu/online"),
            "possibleCpus": read("/sys/devices/system/cpu/possible"),
            "allowedCpus": proc_status("Cpus_allowed_list"),
            "threadsPerCore": cpu.get("Thread(s) per core"),
            "coresPerSocket": cpu.get("Core(s) per socket"),
            "sockets": cpu.get("Socket(s)"),
            "numaNodes": cpu.get("NUMA node(s)"),
            "l3Cache": cpu.get("L3") or cpu.get("L3 cache"),
            "reportedMHz": reported_mhz(),
            "maxMHz": cpu.get("CPU max MHz"),
            "memoryGiB": gib(memory.get("MemTotal")),
            "memoryAvailableGiB": gib(memory.get("MemAvailable")),
            "swapGiB": gib(memory.get("SwapTotal")),
            "cgroupLimits": cgroup_limits(),
            "workspaceDisk": workspace_disk(),
            "blockDevices": block_devices(),
            "kernel": os.uname().release,
            "os": os_name(),
            "uptimeSeconds": float(uptime.split()[0]) if uptime else None,
        },
        "placement": {
            "virtualization": quiet(["systemd-detect-virt"]),
            "hypervisor": cpu.get("Hypervisor vendor"),
            "systemVendor": read("/sys/class/dmi/id/sys_vendor"),
            "product": read("/sys/class/dmi/id/product_name"),
            "boardVendor": read("/sys/class/dmi/id/board_vendor"),
            "biosVendor": read("/sys/class/dmi/id/bios_vendor"),
            "biosVersion": read("/sys/class/dmi/id/bios_version"),
            # Names only: values on a kernel command line can carry tokens.
            "kernelParameters": sorted({part.split("=", 1)[0] for part in (read("/proc/cmdline") or "").split()}),
            "cloud": cloud_metadata(),
            "network": network(),
            "docker": quiet(["docker", "info", "--format", "{{.ServerVersion}} {{.Driver}} {{.DockerRootDir}}"]),
            "runnerName": os.environ.get("RUNNER_NAME"),
            "image": " ".join(filter(None, (os.environ.get("ImageOS"), os.environ.get("ImageVersion")))) or None,
            "environmentNames": sorted(os.environ),
        },
        "cpuTimesAtStart": cpu_times(),
    }


# ── Clock ────────────────────────────────────────────────────────────────


class LoadSampler:
    """Records every distinct CPU, CPU limit and memory state seen while the
    CPUs are loaded, to catch a machine that grows under load."""

    def __init__(self):
        self.seen = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def _loop(self):
        while not self._stop.is_set():
            state = {
                "onlineCpus": read("/sys/devices/system/cpu/online"),
                "cpuLimit": cgroup_limits().get("cpu.max", {}).get("value"),
                "memoryGiB": gib(meminfo().get("MemTotal")),
            }
            if state not in self.seen:
                self.seen.append(state)
            self._stop.wait(0.2)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exception):
        self._stop.set()
        self._thread.join()


def run_clock(binary, threads):
    return json.loads(sh([str(binary), str(threads)]))


def group_clock():
    binary = compile_program("clock")
    cpus = len(os.sched_getaffinity(0))
    single = max((run_clock(binary, 1) for _ in range(3)), key=lambda run: run["totalMHz"])
    with LoadSampler() as sampler:
        all_cpus = run_clock(binary, cpus)
        # More threads than CPUs: a machine that scales under load shows it here.
        oversubscribed = run_clock(binary, cpus * 4)
    return {
        "clock": {
            "singleThreadMHz": single["totalMHz"],
            "allCpusThreads": cpus,
            "allCpusPerThreadMHz": round(statistics.mean(all_cpus["perThreadMHz"])),
            "allCpusSlowestThreadMHz": min(all_cpus["perThreadMHz"]),
            "allCpusTotalGHz": round(all_cpus["totalMHz"] / 1000, 1),
            "oversubscribedThreads": cpus * 4,
            "oversubscribedTotalGHz": round(oversubscribed["totalMHz"] / 1000, 1),
            "seenUnderLoad": sampler.seen,
        }
    }


# ── Disk and download ────────────────────────────────────────────────────


def group_disk():
    binary = compile_program("disk")
    return {"disk": json.loads(sh([str(binary)], cwd=WORKSPACE))}


def timed_download(url, max_seconds=5):
    # A download cut at max_seconds still reports its average speed.
    text = sh(
        ["curl", "-sS", "-L", "-o", "/dev/null", "--max-time", str(max_seconds),
         "-w", "%{speed_download} %{size_download} %{time_total}", url],
        timeout=max_seconds + 10, check=False,
    )
    try:
        speed, size, total = text.split()
    except ValueError:
        return None
    return {"MiBps": round(float(speed) / 2**20, 1), "MiB": round(float(size) / 2**20, 1),
            "seconds": round(float(total), 2)}


def group_download():
    return {
        "download": {
            "kernelOrg": timed_download("https://cdn.kernel.org/pub/linux/kernel/v6.x/linux-6.6.tar.xz"),
            "githubRelease": timed_download(
                "https://github.com/oven-sh/bun/releases/download/bun-v1.3.14/bun-linux-x64.zip"
            ),
        }
    }


# ── Summary ──────────────────────────────────────────────────────────────


def cpu_limit_text(limit):
    if not limit:
        return "none"
    quota, _, period = limit["value"].partition(" ")
    return f"{int(quota) / int(period or 100000):g} CPUs ({limit['cgroup']})"


def steal_percent(start):
    if not start:
        return None
    deltas = [now - then for now, then in zip(cpu_times(), start)]
    total = sum(deltas[:8])
    return round(100 * deltas[7] / total, 2) if total and len(deltas) > 7 else None


def figure(section, *keys):
    value = section
    for key in keys:
        if not isinstance(value, dict):
            return "–"
        value = value.get(key)
    return "–" if value is None else value


def group_summary(results):
    results["steal"] = steal_percent(results.get("cpuTimesAtStart"))
    machine = results.get("machine", {})
    placement = results.get("placement", {})
    clock = results.get("clock", {})
    disk = results.get("disk", {})
    download = results.get("download", {})
    limits = machine.get("cgroupLimits", {})
    memory_limit = limits.get("memory.max")
    workspace = machine.get("workspaceDisk") or {}
    devices = ", ".join(
        " ".join(str(part) for part in (device["name"], f"{device['sizeGiB']} GiB", device["model"], device["transport"]) if part)
        for device in machine.get("blockDevices") or []
    )
    cloud = placement.get("cloud") or {}
    network_facts = placement.get("network") or {}
    under_load = "; ".join(
        f"CPUs {state['onlineCpus']}, limit {state['cpuLimit'] or 'none'}, {state['memoryGiB']} GiB"
        for state in clock.get("seenUnderLoad", [])
    )
    rows = [
        ("Runner", f"{placement.get('runnerName')} · {placement.get('image') or '–'}"),
        ("CPU", machine.get("cpuModel")),
        ("CPUs", f"{machine.get('usableCpus')} usable · online {machine.get('onlineCpus')} · possible "
                 f"{machine.get('possibleCpus')} · {machine.get('threadsPerCore')} threads per core · "
                 f"{machine.get('sockets')} socket(s) · L3 {machine.get('l3Cache')}"),
        ("CPU limit", cpu_limit_text(limits.get("cpu.max"))),
        ("Memory", f"{machine.get('memoryGiB')} GiB · swap {machine.get('swapGiB')} GiB · limit "
                   f"{round(int(memory_limit['value']) / 2**30, 2) if memory_limit else 'none'}"),
        ("Disk", f"workspace {workspace.get('sizeGiB')} GiB ({workspace.get('freeGiB')} free) · "
                 f"{workspace.get('fstype')} on {workspace.get('source')} · {devices or '–'}"),
        ("Reported clock", f"{machine.get('reportedMHz')} MHz · max {machine.get('maxMHz') or '–'}"),
        ("Measured clock, 1 thread", f"{figure(clock, 'singleThreadMHz')} MHz"),
        ("Measured clock, all CPUs", f"{figure(clock, 'allCpusPerThreadMHz')} MHz per thread "
                                     f"(slowest {figure(clock, 'allCpusSlowestThreadMHz')}) over "
                                     f"{figure(clock, 'allCpusThreads')} threads"),
        ("Total compute", f"{figure(clock, 'allCpusTotalGHz')} GHz at {figure(clock, 'allCpusThreads')} threads · "
                          f"{figure(clock, 'oversubscribedTotalGHz')} GHz at "
                          f"{figure(clock, 'oversubscribedThreads')} threads"),
        ("Seen under load", under_load or "–"),
        ("Sequential write / read", f"{figure(disk, 'seqWriteMiBps')} / {figure(disk, 'seqReadMiBps')} MiB/s "
                                    f"over {figure(disk, 'seqWriteMiB')} MiB · direct I/O {figure(disk, 'direct')}"),
        ("4k random read, QD1", f"{figure(disk, 'randReadQd1Iops')} IOPS · p99 {figure(disk, 'randReadQd1P99us')} µs"),
        ("4k synced write", f"{figure(disk, 'syncWriteIops')} IOPS · p99 {figure(disk, 'syncWriteP99us')} µs"),
        ("Download, cdn.kernel.org", f"{figure(download, 'kernelOrg', 'MiBps')} MiB/s"),
        ("Download, github.com release", f"{figure(download, 'githubRelease', 'MiBps')} MiB/s"),
        ("Virtualization", f"{placement.get('virtualization') or 'none'} · hypervisor {placement.get('hypervisor') or '–'}"),
        ("Hardware", f"{placement.get('systemVendor')} · {placement.get('product')} · board "
                     f"{placement.get('boardVendor') or '–'} · BIOS {placement.get('biosVendor')} {placement.get('biosVersion')}"),
        ("Cloud", " · ".join(f"{key} {value}" for key, value in cloud.items() if value) or "no metadata service"),
        ("Network", " · ".join(str(network_facts[key]) for key in ("org", "city", "region", "country", "hostname")
                               if network_facts.get(key)) or "–"),
        ("Kernel", f"{machine.get('kernel')} · {machine.get('os')}"),
        ("Uptime at start", f"{machine.get('uptimeSeconds')} s"),
        ("CPU steal over the job", f"{figure(results, 'steal')} %"),
    ]
    lines = ["| | |", "|---|---|"] + [f"| {name} | {value} |" for name, value in rows]
    errors = results.get("errors")
    if errors:
        lines += ["", "Failed: " + ", ".join(f"{group} ({error})" for group, error in errors.items())]
    table = "\n".join(lines) + "\n"
    print(table)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as summary:
            summary.write(table)


GROUPS = {
    "machine": group_machine,
    "clock": group_clock,
    "disk": group_disk,
    "download": group_download,
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("group", choices=[*GROUPS, "summary"])
    arguments = parser.parse_args()
    results = json.loads(RESULTS.read_text()) if RESULTS.exists() else {}
    if arguments.group == "summary":
        group_summary(results)
        return 0
    status = 0
    try:
        figures = GROUPS[arguments.group]()
        results.update(figures)
        print(json.dumps(figures, indent=2))
    except Exception as error:  # keep the other groups' figures
        print(f"::warning::{arguments.group} failed: {error}", flush=True)
        results.setdefault("errors", {})[arguments.group] = str(error)[:300]
        status = 1
    RESULTS.write_text(json.dumps(results, indent=2) + "\n")
    return status


if __name__ == "__main__":
    sys.exit(main())
