import ctypes
import time
import glob
import os
import argparse
import socket
import re
import struct
import fcntl
import sys
import signal
import subprocess
from pathlib import Path

RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RESET = "\033[0m"

# Linux syscall constants (x86_64)
SYS_PERF_EVENT_OPEN = 298
PERF_FLAG_FD_CLOEXEC = 8

class PerfEventAttr(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("size", ctypes.c_uint32),
        ("config", ctypes.c_uint64),
        ("sample_period", ctypes.c_uint64),
        ("sample_type", ctypes.c_uint64),
        ("read_format", ctypes.c_uint64),
        ("flags", ctypes.c_uint64),
        ("wakeup_events", ctypes.c_uint32),
        ("bp_type", ctypes.c_uint32),
        ("config1", ctypes.c_uint64),
        ("config2", ctypes.c_uint64),
        ("branch_sample_type", ctypes.c_uint64),
        ("sample_regs_user", ctypes.c_uint64),
        ("sample_stack_user", ctypes.c_uint32),
        ("clockid", ctypes.c_int32),
        ("sample_regs_intr", ctypes.c_uint64),
        ("aux_watermark", ctypes.c_uint32),
        ("sample_max_stack", ctypes.c_uint16),
        ("__reserved_2", ctypes.c_uint16),
    ]

libc = ctypes.CDLL("libc.so.6", use_errno=True)

libc.syscall.restype = ctypes.c_long
libc.syscall.argtypes = [
    ctypes.c_long,
    ctypes.POINTER(PerfEventAttr),
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_ulong,
]

def perf_event_open(pmu_type: int, config: int, cpu: int) -> int:
    attr = PerfEventAttr()
    attr.type = pmu_type
    attr.size = ctypes.sizeof(PerfEventAttr)
    attr.config = config

    # pid = -1 (all processes), cpu = target socket's representative CPU, group_fd = -1
    fd = libc.syscall(
        SYS_PERF_EVENT_OPEN,
        ctypes.byref(attr),
        -1,
        cpu,
        -1,
        PERF_FLAG_FD_CLOEXEC,
    )
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return fd

def _parse_cpumask(s):
    cpus = []
    for part in s.strip().split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")
            cpus.extend(range(int(a), int(b) + 1))
        else:
            cpus.append(int(part))
    return cpus

def _get_pmu_format(dev_path, field):
    with open(os.path.join(dev_path, "format", field)) as f:
        target, _, bit_range = f.read().strip().partition(":")
    start_str, _, _ = bit_range.partition("-")
    return target, int(start_str)

def _encode_df_raw(df_dev, event, umask):
    """Encode raw (event, umask) using sysfs format bitfields (e.g., event=0-7,32-37)."""
    config = 0
    for key, val in (("event", event), ("umask", umask)):
        fmt_path = f"{df_dev}/format/{key}"
        if not os.path.exists(fmt_path):
            continue
        with open(fmt_path) as ff:
            fmt = ff.read().strip()
        _, bit_ranges = fmt.split(":", 1)
        src_offset = 0
        for r in bit_ranges.split(","):
            lo, hi = map(int, r.split("-")) if "-" in r else (int(r), int(r))
            width = hi - lo + 1
            config |= ((val >> src_offset) & ((1 << width) - 1)) << lo
            src_offset += width
    return config

def open_upi_counters(event=0x02, umask=0x0f):
    fds = []
    config = event | (umask << 8)
    intel_patterns = [
        ("/sys/bus/event_source/devices/uncore_upi_*", 0x02, 0x0f, 8),
        ("/sys/bus/event_source/devices/uncore_qpi_*", 0x02, 0x0f, 8),  # TxL_FLITS.ALL_DATA
    ]
    for pattern, ev_code, umask_code, bytes_per_beat in intel_patterns:
        config = ev_code | (umask_code << 8)
        for dev in sorted(glob.glob(pattern)):
            try:
                with open(f"{dev}/type") as f:
                    pmu_type = int(f.read())
                with open(f"{dev}/cpumask") as f:
                    cpus = _parse_cpumask(f.read())
                for cpu in cpus:
                    fds.append((perf_event_open(pmu_type, config, cpu), bytes_per_beat))
            except (OSError, ValueError, IndexError):
                continue

    # 2. AMD Data Fabric Inter-Socket Infinity Fabric (32 bytes per beat) #modprobe amd_uncore
    df_dev = "/sys/bus/event_source/devices/amd_df"
    if os.path.isdir(df_dev):
        try:
            with open(f"{df_dev}/type") as f:
                pmu_type = int(f.read())
            with open(f"{df_dev}/cpumask") as f:
                cpus = _parse_cpumask(f.read())

            events_dir = f"{df_dev}/events"
            if os.path.isdir(events_dir):
                # Zen 2 / Zen 3: sysfs named events exist
                ev_paths = sorted(
                    glob.glob(f"{events_dir}/local_socket_inf*_inbound_data_beats_ccm*")
                )
                df_events = [
                    os.path.basename(p)
                    for p in ev_paths
                    if not p.endswith((".unit", ".scale"))
                ]
                scale = max(1.0, len(df_events) / 4.0)
                for ev in df_events:
                    df_config = _parse_sysfs_event_config(df_dev, ev)
                    for cpu in cpus:
                        fds.append((perf_event_open(pmu_type, df_config, cpu), 32 * scale))
            else:
                # Zen 4 / Zen 5 (DFv4, e.g., EPYC 9654 Genoa): raw xGMI data beat codes
                # 4 xGMI links (0x16..0x19) fit in the 4 hardware DF counters (no multiplexing)
                for ev_code in (0x16, 0x17, 0x18, 0x19):
                    df_config = _encode_df_raw(df_dev, ev_code, 0x02)
                    for cpu in cpus:
                        fds.append((perf_event_open(pmu_type, df_config, cpu), 32))
        except (OSError, ValueError, IndexError):
            pass

    return fds

def close_upi_counters(perf_fds):
    for fd,scale in perf_fds or []:
        os.close(fd)

def read_perf_counters(fds):
    total = 0
    for fd,scale in fds or []:
        data = os.read(fd, 8)
        if len(data) == 8:                     # 防短读时报 struct.error
            total += struct.unpack("Q", data)[0] * scale
    return total

def acquire_runlock(lock_path="/tmp/tcpstats.lock"):
  # 必须保持文件句柄在程序运行期间一直打开，否则关闭或被垃圾回收会自动释放锁
  # lock_file = open(lock_path, "w")
  lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
  lock_file = os.fdopen(lock_fd, "r+")
  try:
    if os.name == "nt":  # Windows 系统
      import msvcrt

      # LK_NBLCK: 非阻塞锁定 1 个字节
      msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
    else:  # Linux / macOS 系统
      import fcntl

      # LOCK_EX: 排他锁 | LOCK_NB: 非阻塞
      fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    return lock_file
  except (IOError, OSError):
    lock_file.close()
    return None

def getlocalip():
    hostname = socket.gethostname()
    match = re.search(r'(\d{1,3})-(\d{1,3})-(\d{1,3})-(\d{1,3})$', hostname)
    if match:
        local_ip = ".".join(match.groups())
        return ".".join(local_ip.split(".")[1:4])
    else:
        try:
            local_ip = socket.gethostbyname(hostname)
            return ".".join(local_ip.split(".")[1:4])
        except socket.gaierror:
            return "Unknown"

def get_traffic_ip(phynics):
    highest_iface = None
    max_bytes = -1

    # 1. Find the interface with the highest historical traffic (RX + TX bytes)
    try:
        with open("/proc/net/dev", "r") as f:
            lines = f.readlines()[2:]  # Skip the two header lines

        for line in lines:
            if not line.strip():
                continue
            parts = line.split()
            iface = parts[0].strip(":").lower()

            # Skip loopback interface
            if len(phynics) == 0:
                if iface in ["lo", "loopback"]:
                    continue
                if iface.startswith("docker") or iface.startswith("veth") or iface.startswith("br-"):
                    continue
            else:
                if iface not in phynics:
                    continue

            # RX bytes is index 1, TX bytes is index 9
            rx_bytes = int(parts[1])
            tx_bytes = int(parts[9])
            total_bytes = rx_bytes + tx_bytes

            if total_bytes > max_bytes:
                max_bytes = total_bytes
                highest_iface = iface
    except FileNotFoundError:
        return getlocalip()

    if not highest_iface:
        return getlocalip()

    # 2. Get the IPv4 address of the selected interface using standard system calls (ioctl)
    ip_address = ""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # SIOCGIFADDR constant code is 0x8915 to query IP from interface name
        # Pack the interface name into a 32-byte C-struct buffer
        iface_pack = struct.pack('256s', highest_iface.encode('utf-8')[:15])
        packed_ip = fcntl.ioctl(s.fileno(), 0x8915, iface_pack)[20:24]
        ip_address = socket.inet_ntoa(packed_ip)
        ip_address = ".".join(ip_address.split(".")[1:4])
    except Exception:
        ip_address = getlocalip()
        pass # Fallback if interface does not have an IP address configured

    return ip_address

def get_linux_physical_nics():
    net_dir = '/sys/class/net'
    physical_interfaces = []
    bonding_interfaces = []

    if not os.path.exists(net_dir):
        return physical_interfaces

    for interface in os.listdir(net_dir):
        if interface in ["lo", "loopback"]:
            continue
        path = os.path.join(net_dir, interface)
        # Check where the symlink points. Virtual interfaces contain "/virtual/" in the path.
        if os.path.islink(path):
            net_device_path = os.path.join(path, "device")
            bond_slaves_path = os.path.join(path, "bonding", "slaves")
            if not os.path.exists(bond_slaves_path) and not os.path.exists(net_device_path):
                continue
            physical_interfaces.append(interface)
            if os.path.exists(bond_slaves_path):
                with open(bond_slaves_path, "r") as f:
                    slaves = f.read().strip().split()
                    bonding_interfaces.extend(slaves)

    for item in bonding_interfaces:
        while item in physical_interfaces:
            physical_interfaces.remove(item)

    return physical_interfaces

def parse_tcp_proc_file(filepath):
    """Parses a /proc/net/tcp file and yields (send_q, recv_q, st, tr, tr->when) for each connection."""
    if not os.path.exists(filepath):
        return

    with open(filepath, 'r') as f:
        # Skip the header line
        next(f, None)

        for line in f:
            parts = line.strip().split()
            if len(parts) < 5:
                continue

            # The 5th column (index 4) contains "tx_queue:rx_queue" in hex format
            # Example: "00000000:00000000"
            try:
                tx_hex, rx_hex = parts[4].split(':')
                send_q = int(tx_hex, 16)
                recv_q = int(rx_hex, 16)
                st = int(parts[3], 16)
                tr_hex, tm_hex = parts[5].split(':')
                tr = int(tr_hex, 16)
                tm = int(tm_hex, 16)
                yield send_q, recv_q, st, tr, tm
            except (ValueError, IndexError):
                continue

def _read_memfree_pct(file_path):
    """從指定的 meminfo 檔案中提取 MemFree (單位: KB)"""
    if not os.path.exists(file_path):
        return None

    mem_free = 0
    mem_total = 0
    with open(file_path, "r") as f:
        for line in f:
            if "MemFree:" in line:
                match = re.search(r"MemFree:\s+(\d+)\s+kB", line)
                if match:
                    mem_free = int(match.group(1))
            if "MemTotal:" in line:
                match = re.search(r"MemTotal:\s+(\d+)\s+kB", line)
                if match:
                    mem_total = int(match.group(1))

    return int(100 * mem_free/(mem_total+1))


def get_min_free_memory_gb():
    """獲取 NUMA 節點中最小的 MemFree，若不支援 NUMA 則回傳系統 MemFree (單位: GB)"""
    node_files = glob.glob("/sys/devices/system/node/node[0-9]*/meminfo")

    numa_frees = []
    for path in node_files:
        free_kb = _read_memfree_pct(path)
        if free_kb is not None:
            numa_frees.append(free_kb)

    # 若有偵測到 NUMA 節點，取最小值；否則讀取系統整體的 /proc/meminfo
    if numa_frees:
        min_free_pct = min(numa_frees)
    else:
        min_free_pct = _read_memfree_pct("/proc/meminfo") or 0

    return min_free_pct

NVME_DISK_PATTERN = re.compile(r"^nvme\d+n\d+$")

def get_nvme_stats(devices, phynics):
    stats = {}
    with open("/proc/diskstats", "r") as f:
        for line in f:
            fields = line.split()
            dev_name = fields[2]
            if (devices and dev_name in phynics) or (not devices and NVME_DISK_PATTERN.match(dev_name)):
                stats[dev_name] = (
                    int(fields[3]),  # reads completed
                    int(fields[6]),  # time spent reading (ms)
                    int(fields[7]),  # writes completed
                    int(fields[10]), # time spent writing (ms)
                    int(fields[5]),  # read 512 sectors
                    int(fields[9]),  # write 512 sectors
                    int(fields[11]), # active io requests
                )
    return stats

def get_cpu_stats():
    stats = {}
    try:
        with open('/proc/stat', 'r') as f:
            for line in f:
                if line.startswith('cpu'):
                    if line.startswith('cpu '):
                        continue
                    # Split fields and convert to integers, skipping the string label 'cpu'
                    rawfld = line.split()
                    fields = [int(x) for x in rawfld[1:]]
                    stats[rawfld[0]] = (
                        fields[3], # idle
                        fields[4], # iowait
                        fields[6], # softirq
                        sum(fields)
                    )
    except FileNotFoundError:
        pass
    return stats

def read_metrics(phynics, perf_fds):
    metrics = {
        "TcpExt": {},
        "InSegs": 0,
        "OutSegs": 0,
        "RetransSegs":0,
        "NICRxDrops":0,
        "NICTxDrops":0
    }

    metrics["NumaNodeTraffic"] = read_perf_counters(perf_fds)

    try:
        with open("/proc/net/netstat", "r") as f:
            headers = None
            for line in f:
                if not line.startswith("TcpExt:"):
                    continue
                fields = line.strip().split()[1:]
                if headers is None:
                    headers = fields
                else:
                    metrics["TcpExt"] = dict(zip(headers, [int(x) for x in fields]))
                    break
    except FileNotFoundError:
        pass

    try:
        with open("/proc/net/snmp", "r") as f:
            tcp_headers = None
            for line in f:
                if not line.startswith("Tcp:"):
                    continue
                fields = line.strip().split()[1:]
                if tcp_headers is None:
                    tcp_headers = fields
                else:
                    snmp_dict = dict(zip(tcp_headers, fields))
                    metrics["InSegs"] = int(snmp_dict.get("InSegs", 0))
                    metrics["OutSegs"] = int(snmp_dict.get("OutSegs", 0))
                    metrics["RetransSegs"] = int(snmp_dict.get("RetransSegs", 0))
                    metrics["ActiveOpens"] = int(snmp_dict.get("ActiveOpens", 0))
                    metrics["PassiveOpens"] = int(snmp_dict.get("PassiveOpens", 0))
                    break
    except FileNotFoundError:
        pass

    total_time_squeeze = 0
    try:
        with open("/proc/net/softnet_stat", 'r') as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3:
                    # 第二列：dropped
                    # total_dropped += int(parts[1], 16)
                    # 第三列：time_squeeze
                    total_time_squeeze += int(parts[2], 16)
    except FileNotFoundError:
        # 若非 Linux 系統或路徑不對，返回 0, 0 或拋出異常
        pass
    metrics["TimeSqueeze"] = total_time_squeeze

    #total_cpu_time = 0
    #idle_cpu_time = 0
    #iowait_cpu_time = 0
    #softirq_cpu_time = 0
    #try:
    #    with open('/proc/stat', 'r') as f:
    #        for line in f:
    #            if line.startswith('cpu '):
    #                # Split fields and convert to integers, skipping the string label 'cpu'
    #                fields = [int(x) for x in line.split()[1:]]
    #                # In /proc/stat columns:
    #                # 0:user, 1:nice, 2:system, 3:idle, 4:iowait, 5:irq, 6:softirq, 7:steal...
    #                idle_cpu_time = fields[3] # idle
    #                iowait_cpu_time = fields[4] # iowait
    #                softirq_cpu_time = fields[6] # softirq
    #                total_cpu_time = sum(fields)
    #                break
    #except FileNotFoundError:
    #    pass
    #metrics["TotalCPUTime"] = total_cpu_time
    #metrics["IdleCPUTime"] = idle_cpu_time
    #metrics["IoWaitCPUTime"] = iowait_cpu_time
    #metrics["SoftIrqCPUTime"] = softirq_cpu_time

    # Automatically fetches and iterates through all available interfaces
    nic_rx_pkts = 0
    nic_rx_drop = 0
    nic_rx_errs = 0
    nic_rx_byte = 0
    nic_tx_byte = 0
    try:
        with open("/proc/net/dev", "r") as f:
            lines = f.readlines()
            for line in lines[2:]:
                if ":" not in line:
                    continue
                iface, vals_raw = line.split(":", 1)
                iface = iface.strip().lower()
                if len(phynics) == 0:
                    if iface in ["lo", "loopback"]:
                        continue
                    if iface.startswith("docker") or iface.startswith("veth") or iface.startswith("br-"):
                        continue
                else:
                    if iface not in phynics:
                        continue
                vals = vals_raw.split()
                try:
                    nic_rx_byte += int(vals[0])
                    nic_rx_pkts += int(vals[1])
                    nic_rx_errs += int(vals[2])
                    nic_rx_drop += int(vals[3])
                    nic_tx_byte += int(vals[8])
                except IndexError:
                    pass

    except FileNotFoundError:
        pass

    metrics["NICRxPkts"] = nic_rx_pkts
    metrics["NICRxErrs"] = nic_rx_errs
    metrics["NICRxDrop"] = nic_rx_drop
    metrics["NICRxByte"] = nic_rx_byte
    metrics["NICTxByte"] = nic_tx_byte

    arp_table_fulls = 0
    try:
        with open("/proc/net/stat/arp_cache", "r") as f:
            idx_arpfull = -1
            for line in f:
                fields = line.strip().split()
                if idx_arpfull == -1:
                    idx_arpfull = fields.index("table_fulls")
                else:
                    arp_table_fulls += int(fields[idx_arpfull],16)
    except FileNotFoundError:
        pass
    metrics["ArpTableFull"] = arp_table_fulls

    rt_cache_in_slow = 0
    rt_cache_out_slow = 0
    try:
        with open("/proc/net/stat/rt_cache", "r") as f:
            idx_in_slow = -1
            idx_out_slow = -1
            for line in f:
                fields = line.strip().split()
                if idx_in_slow == -1:
                    idx_in_slow = fields.index("in_slow_tot")
                    idx_out_slow = fields.index("out_slow_tot")
                else:
                    rt_cache_in_slow += int(fields[idx_in_slow],16)
                    rt_cache_out_slow += int(fields[idx_out_slow],16)
    except FileNotFoundError:
        pass
    metrics["RouteCacheInSlow"] = rt_cache_in_slow
    metrics["RouteCacheOutSlow"] = rt_cache_out_slow

    numa_hint_faults_all = 0
    numa_hint_faults_local = 0
    try:
        with open("/proc/vmstat", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) == 2:
                    if parts[0] == "numa_hint_faults":
                        numa_hint_faults_all = int(parts[1])
                        continue
                    if parts[0] == "numa_hint_faults_local":
                        numa_hint_faults_local = int(parts[1])
                        continue
    except FileNotFoundError:
        pass
    metrics["NumaFaultAll"] = numa_hint_faults_all
    metrics["NumaFaultLocal"] = numa_hint_faults_local

    sensor_abnormal_cnt = 0
    for input_path in Path("/sys/class/hwmon").glob("hwmon*/temp*_input"):
        # 优先使用 _crit，不存在则回退到 _highest
        crit_path = input_path.with_name(
            input_path.name.replace("_input", "_crit")
        )
        max_path = input_path.with_name(
            input_path.name.replace("_input", "_max")
        )
        if max_path.is_file():
            threshold_path = max_path
        elif crit_path.is_file():
            threshold_path = crit_path
        else:
            continue
        try:
            input_val = int(input_path.read_text().strip())
            threshold_val = int(threshold_path.read_text().strip())
            if input_val > threshold_val:
                sensor_abnormal_cnt += 1
        except (OSError, ValueError):
            continue
    metrics["SensorAbnormal"] = sensor_abnormal_cnt

    return metrics

def remove_dot_suffix(s):
    return s[:-1] if s.endswith(".") else s

def get_delta(curr, prev):
    if curr >= prev:
        return curr - prev
    return curr

def get_val3_ptr(val):
    if val < 1000:
        return str(val)
    val = int(val / 1000)
    if val < 100:
        return str(val)+"K"
    elif val < 1000:
        val = int(val / 10)
        return str(val)+"W"
    else:
        val = int(val / 1000)
    return str(val)+"M"

def get_val4_ptr(val):
    if val < 10000:
        return str(val)
    val = int(val / 1000)
    if val < 1000:
        return str(val)+"K"
    val = val / 1000
    return remove_dot_suffix(f"{val:.2f}"[0:3])+"M"

def get_byte_ptr(val):
    if val < 10000:
        return str(val)
    val = val / 1000
    if val < 1000:
        return remove_dot_suffix(f"{val:.2f}"[0:3])+"K"
    val = val / 1000
    if val < 1000:
        return remove_dot_suffix(f"{val:.2f}"[0:3])+"M"
    val = val / 1000
    return remove_dot_suffix(f"{val:.2f}"[0:3])+"G"

def get_color_pct(mark1, mark2, pct, pstr):
    if pct < mark1:
        return GREEN+pstr+RESET
    if pct < mark2:
        return YELLOW+pstr+RESET
    return RED+pstr+RESET

def get_color_free(mark1, mark2, pct, pstr):
    if pct > mark2:
        return GREEN+pstr+RESET
    if pct > mark1:
        return YELLOW+pstr+RESET
    return RED+pstr+RESET

def get_pct_str(delta, base):
    if base == 0:
        return "0.00"
    pct = (delta / base) * 10000
    pstr = remove_dot_suffix(f"{pct:.2f}"[0:4])
    return get_color_pct(10.0, 100.0, pct, pstr.rjust(4,' '))

def get_jiltertime(val, hz):
    tim = (1 * val) / hz
    return remove_dot_suffix(f"{tim:.3f}"[0:4])

def main():
    parser = argparse.ArgumentParser(
        description="TCP Quality Monitor Command Line Arguments."
    )

    parser.add_argument(
        "-i", "--interval",
        type=int,
        default=10,
        help="Interval in seconds (default: 10)"
    )

    parser.add_argument(
        "-c", "--count",
        type=int,
        default=0,
        help="Loop count (default: 0)"
    )

    parser.add_argument(
        "-l", "--log",
        type=str,
        default=None,
        help="Output log file"
    )

    parser.add_argument(
        "-d", "--devices",
        type=str,
        default=None,
        help="NICs and NVME devices list"
    )

    parser.add_argument(
        "--worker",
        action="store_true",
        help=argparse.SUPPRESS
    )

    args = parser.parse_args()

    rows = 0
    phynics = get_linux_physical_nics()
    if args.devices:
        phynics = args.devices.split(",")
    localip = get_traffic_ip(phynics)
    cpuhz = os.sysconf(os.sysconf_names['SC_CLK_TCK'])

    # Formatted explicitly to prevent separate % symbol tracking shift artifacts
    header_fmt = ("{:<13} {:11}| {:>2} {:>2} {:>2} {:>2} {:>2} {:>3} {:>3} {:>3} {:>2} | {:>3} {:>3} {:>3} {:>3} {:>3} | {:>3} {:>4} {:>3} {:>4} {:>4} "
                 "{:>4} {:>4} {:>4} | {:>4} {:>4} {:>4} {:>4} {:>3} {:>4} | {:>3} {:>4} {:>3} {:>4} | {:>3} {:>4} {:>3} {:>3} {:>4} | {:>3} {:>4} {:>3} {:>3}")
    row_fmt    = ("{:<13} {:<11}| {:>2} {:>2} {:>2} {:>2d} {:>2} {:>3} {:>3} {:>3} {:>2d} | {:>3} {:>3} {:>3} {:>3} {:>3} | {:>3} {:>4} {:>3} {:>4} {:>4} "
                 "{:>4} {:>4} {:>4} | {:>4} {:>4} {:>4} {:>4} {:>3} {:>4} | {:>3} {:>4} {:>3} {:>4} | {:>3} {:>4} {:>3} {:>3} {:>4} | {:>3} {:>4} {:>3} {:>3}")

    proc_files = {
        'IPv4 TCP': '/proc/net/tcp',
        'IPv6 TCP': '/proc/net/tcp6'
    }

    lock_handle = acquire_runlock("/tmp/tcpstats.lock")
    if not lock_handle:
        print("another instance is running")
        sys.stdout.flush()
        sys.exit(1)

    if args.log and not args.worker:
        os.environ["PYTHONUNBUFFERED"] = "1"
        cmd = [sys.executable] + sys.argv + ["--worker"]
        with open(args.log, "a", buffering=1) as log_file:
            subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_file, stderr=subprocess.STDOUT, start_new_session=True, close_fds=True)
        print("started")
        sys.exit(0)

    # Ignore SIGHUP (Unix/macOS only)
    if hasattr(signal, 'SIGHUP'):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    perf_fds = open_upi_counters(event=0x02, umask=0x0f)
    prev = read_metrics(phynics, perf_fds)
    prev_nvme = get_nvme_stats(args.devices, phynics)
    prev_cpus = get_cpu_stats()
    start_time = time.time()
    elapsed_time = 0
    loop_count = 0

    if args.interval < 5:
        args.interval = 5

    autoload_path = os.path.abspath(__file__)
    autoload_mtime = os.path.getmtime(autoload_path)
    stop_file_path = Path("tcpstats.stop")

    try:
        while args.count <= 0 or loop_count < args.count:
            if stop_file_path.is_file():
                stop_file_path.unlink(missing_ok=True)
                break
            current_mtime = os.path.getmtime(autoload_path)
            if current_mtime != autoload_mtime:
                autoload_mtime = current_mtime
                close_upi_counters(perf_fds)
                os.environ["PYTHONUNBUFFERED"] = "1"
                sys.stdout.flush()
                sys.stderr.flush()
                lock_handle.close()
                os.execv(sys.executable, [sys.executable] + sys.argv)
            elapsed_time = time.time() - start_time
            if elapsed_time < args.interval/5.0:
                time.sleep(args.interval - elapsed_time)
            else:
                time.sleep(args.interval)
            elapsed_time = time.time() - start_time
            start_time = time.time()
            loop_count += 1
            curr = read_metrics(phynics, perf_fds)
            curr_nvme = get_nvme_stats(args.devices, phynics)
            curr_cpus = get_cpu_stats()

            non_zero_recv = 0
            non_zero_send = 0
            sock_recv_buf = 0
            sock_send_buf = 0
            total_tcp_conns = 0
            time_wait_conns = 0
            trans_wait_time = 0
            probe_wait_time = 0
            trans_wait_maxt = 0
            for label, filepath in proc_files.items():
                file_recv = 0
                file_send = 0
                for send_q, recv_q, st, tr, tm in parse_tcp_proc_file(filepath):
                    if st != 1 or tr == 3:
                        if tr == 3:
                            time_wait_conns += 1
                        continue
                    if recv_q > 0:
                        file_recv += 1
                        sock_recv_buf += recv_q
                    if send_q > 0:
                        file_send += 1
                        sock_send_buf += send_q
                    total_tcp_conns += 1
                    if tr == 1:
                        trans_wait_time += tm
                        trans_wait_maxt = max(trans_wait_maxt, tm)
                    if tr == 4:
                        probe_wait_time += tm
                non_zero_recv += file_recv
                non_zero_send += file_send

            nvme_read_latency = 0.0
            nvme_write_latency = 0.0
            nvme_read_iops = 0
            nvme_write_iops = 0
            nvme_read_sectors = 0
            nvme_write_sectors = 0
            nvme_io_active = 0
            for dev, (r, r_ms, w, w_ms, r_secs, w_secs, ioact) in curr_nvme.items():
                if dev not in prev_nvme:
                    continue
                pr, pr_ms, pw, pw_ms, pr_secs, pw_secs, pioact = prev_nvme[dev]
                dr, dr_ms, dr_secs = r - pr, r_ms - pr_ms, r_secs - pr_secs
                if dr > 100:
                    nvme_read_latency = max(nvme_read_latency, dr_ms / dr)
                    nvme_read_iops = max(nvme_read_iops, dr)
                    nvme_read_sectors = max(nvme_read_sectors, dr_secs)
                    nvme_io_active = max(nvme_io_active, ioact)
                dw, dw_ms, dw_secs = w - pw, w_ms - pw_ms, w_secs - pw_secs
                if dw > 10:
                    nvme_write_latency = max(nvme_write_latency, dw_ms / dw)
                    nvme_write_iops = max(nvme_write_iops, dw)
                    nvme_write_sectors = max(nvme_write_sectors, dw_secs)
                    nvme_io_active = max(nvme_io_active, ioact)

            all_cpu_idle = 0
            all_cpu_iowait = 0
            all_cpu_softirq = 0
            all_cpu_allcpu = 0
            for coreid, (idle, iowait, softirq, allcpu) in curr_cpus.items():
                if coreid not in prev_cpus:
                    continue
                pidle, piowait, psoftirq, pallcpu = prev_cpus[coreid]
                didle, diowait, dsoftirq, dallcpu = idle - pidle, iowait - piowait, softirq - psoftirq, allcpu - pallcpu
                if min(didle, diowait, dsoftirq, dallcpu) < 0:
                    continue
                if dallcpu <= 0 or 1000 * didle / dallcpu >= 990:
                    continue
                all_cpu_idle += didle
                all_cpu_iowait += diowait
                all_cpu_softirq += dsoftirq
                all_cpu_allcpu += dallcpu
            idle_percent = int(100 * all_cpu_idle / all_cpu_allcpu) if all_cpu_allcpu > 0 else 99
            iowait_percent = int(100 * all_cpu_iowait / all_cpu_allcpu) if all_cpu_allcpu > 0 else 0
            softirq_percent = int(100 * all_cpu_softirq / all_cpu_allcpu) if all_cpu_allcpu > 0 else 0

            timestamp = time.strftime("%y%m%dT%H%M%S")
            if rows % 20 == 0:
                print(header_fmt.format(
                    timestamp, "IP", "ID", "WA", "SI", "NB" if perf_fds else "NF", "MF", "Sqz", "Arp", "Rou", "SS", "Act", "Rds", "Rtm", "Wts", "Wtm", "RX‰", "Rmem",
                    "TX‰", "Wmem", "Conn", "AckW", "MaxW", "PrbW", "TSeg", "TByt", "RSeg", "RByt", "Rtr", "Pct‱", "Fal", "Pct‱", "TmO", "Pct‱", "KDp", "Pct‱", "NDp",
                    "Err", "Pct‱", "Ofo", "Pct‱", "Zro", "Wnt"
                ))
                print("-" * 212)
            rows = rows + 1

            if not perf_fds:
                numa_fault_all = get_delta(curr["NumaFaultAll"], prev["NumaFaultAll"])
                numa_fault_local = get_delta(curr["NumaFaultLocal"], prev["NumaFaultLocal"])
                numa_node_traffic = int(100 * (numa_fault_all - numa_fault_local) / (numa_fault_all+100)) if numa_fault_all > 0 else 0
            else:
                numa_node_traffic = int(get_delta(curr["NumaNodeTraffic"], prev["NumaNodeTraffic"]) / (1024 * 1024 * 1024) / elapsed_time)
            min_free_pct = get_min_free_memory_gb()

            out_delta = get_delta(curr["OutSegs"], prev["OutSegs"])
            in_delta = get_delta(curr["InSegs"], prev["InSegs"])
            retrans_delta = get_delta(curr["RetransSegs"], prev["RetransSegs"])
            nic_rx_pkts = get_delta(curr["NICRxPkts"], prev["NICRxPkts"])
            nic_rx_drop = get_delta(curr["NICRxDrop"], prev["NICRxDrop"])
            nic_rx_errs = get_delta(curr["NICRxErrs"], prev["NICRxErrs"])
            nic_rx_byte = get_delta(curr["NICRxByte"], prev["NICRxByte"])
            nic_tx_byte = get_delta(curr["NICTxByte"], prev["NICTxByte"])
            arp_table_full = get_delta(curr["ArpTableFull"], prev["ArpTableFull"])
            rtcache_in_slow = get_delta(curr["RouteCacheInSlow"], prev["RouteCacheInSlow"])
            rtcache_out_slow = get_delta(curr["RouteCacheOutSlow"], prev["RouteCacheOutSlow"])
            sensor_abnormal_cnt = curr["SensorAbnormal"]
            time_squeeze  = get_delta(curr["TimeSqueeze"], prev["TimeSqueeze"])
            active_opens  = get_delta(curr["ActiveOpens"], prev["ActiveOpens"])
            passive_opens = get_delta(curr["PassiveOpens"], prev["PassiveOpens"])
            #total_cpu_time = get_delta(curr["TotalCPUTime"], prev["TotalCPUTime"])
            #idle_cpu_time = get_delta(curr["IdleCPUTime"], prev["IdleCPUTime"])
            #iowait_cpu_time = get_delta(curr["IoWaitCPUTime"], prev["IoWaitCPUTime"])
            #softirq_cpu_time = get_delta(curr["SoftIrqCPUTime"], prev["SoftIrqCPUTime"])
            #idle_percent = int((idle_cpu_time / (total_cpu_time + 1)) * 100)
            #iowait_percent = int((iowait_cpu_time / (total_cpu_time + 1)) * 100)
            #softirq_percent = int((softirq_cpu_time / (total_cpu_time + 1)) * 100)

            tcp_ext_curr = curr["TcpExt"]
            tcp_ext_prev = prev["TcpExt"]

            rcv_pruned = get_delta(tcp_ext_curr.get("RcvPruned", 0), tcp_ext_prev.get("RcvPruned", 0))
            ofo_pruned = get_delta(tcp_ext_curr.get("OfoPruned", 0), tcp_ext_prev.get("OfoPruned", 0))
            all_pruned = rcv_pruned + rcv_pruned

            orig_datasent = get_delta(tcp_ext_curr.get("TCPOrigDataSent", 0), tcp_ext_prev.get("TCPOrigDataSent", 0))
            total_retransm = retrans_delta

            lost_retrans = get_delta(tcp_ext_curr.get("TCPLostRetransmit", 0), tcp_ext_prev.get("TCPLostRetransmit", 0))
            fail_retrans = get_delta(tcp_ext_curr.get("TCPRetransFail", 0), tcp_ext_prev.get("TCPRetransFail", 0))
            total_retransfail = lost_retrans + fail_retrans

            timeouts = get_delta(tcp_ext_curr.get("TCPTimeouts", 0), tcp_ext_prev.get("TCPTimeouts", 0))
            loss_probes = get_delta(tcp_ext_curr.get("TCPLossProbes", 0), tcp_ext_prev.get("TCPLossProbes", 0))

            backlog_drop = get_delta(tcp_ext_curr.get("TCPBacklogDrop", 0), tcp_ext_prev.get("TCPBacklogDrop", 0))
            memalloc_drop = get_delta(tcp_ext_curr.get("PFMemallocDrop", 0), tcp_ext_prev.get("PFMemallocDrop", 0))
            accept_drop = get_delta(tcp_ext_curr.get("TCPDeferAcceptDrop", 0), tcp_ext_prev.get("TCPDeferAcceptDrop", 0))
            sendfull_drop = get_delta(tcp_ext_curr.get("TCPReqQFullDrop", 0), tcp_ext_prev.get("TCPReqQFullDrop", 0))
            recvfull_drop = get_delta(tcp_ext_curr.get("TCPRcvQDrop", 0), tcp_ext_prev.get("TCPRcvQDrop", 0))
            zerowind_drop = get_delta(tcp_ext_curr.get("TCPZeroWindowDrop", 0), tcp_ext_prev.get("TCPZeroWindowDrop", 0))
            ofo_drop = get_delta(tcp_ext_curr.get("TCPOFODrop", 0), tcp_ext_prev.get("TCPOFODrop", 0))
            total_indrop = backlog_drop + memalloc_drop + accept_drop + sendfull_drop + recvfull_drop + zerowind_drop + ofo_drop
            ofo_queue = get_delta(tcp_ext_curr.get("TCPOFOQueue", 0), tcp_ext_prev.get("TCPOFOQueue", 0)) #receive reorder
            sack_reorder = get_delta(tcp_ext_curr.get("TCPSACKReorder", 0), tcp_ext_prev.get("TCPSACKReorder", 0)) #send reorder

            to_zero_win = get_delta(tcp_ext_curr.get("TCPToZeroWindowAdv", 0), tcp_ext_prev.get("TCPToZeroWindowAdv", 0))
            from_zero_win = get_delta(tcp_ext_curr.get("TCPFromZeroWindowAdv", 0), tcp_ext_prev.get("TCPFromZeroWindowAdv", 0))
            want_zero_win = get_delta(tcp_ext_curr.get("TCPWantZeroWindowAdv", 0), tcp_ext_prev.get("TCPWantZeroWindowAdv", 0))

            #timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
            print(row_fmt.format(
                timestamp, localip,
                get_color_free(20, 40, idle_percent, get_val3_ptr(idle_percent).rjust(2, ' ')),
                get_color_pct(30, 50, iowait_percent, get_val3_ptr(iowait_percent).rjust(2, ' ')),
                get_color_pct(10, 20, softirq_percent, get_val3_ptr(softirq_percent).rjust(2, ' ')),
                numa_node_traffic, 
                get_color_free(10, 50, min_free_pct, get_val3_ptr(min_free_pct).rjust(2, ' ')),
                get_color_pct(50, 500, time_squeeze/elapsed_time, get_val3_ptr(time_squeeze).rjust(3, ' ')),
                get_color_pct(10, 100, int(arp_table_full/elapsed_time), get_val3_ptr(int(arp_table_full/elapsed_time)).rjust(3, ' ')), 
                get_color_pct(100, 1000, int((rtcache_in_slow + rtcache_out_slow)/elapsed_time), get_val3_ptr(int((rtcache_in_slow + rtcache_out_slow)/elapsed_time)).rjust(3, ' ')),
                sensor_abnormal_cnt,
                get_val3_ptr(nvme_io_active),
                get_val3_ptr(int(nvme_read_iops / elapsed_time)),
                #get_val3_ptr(int((nvme_read_sectors * 512) / (1024 * 1024) / elapsed_time)),
                get_color_pct(10, 100, 10 * nvme_read_latency, get_val3_ptr(int(10 * nvme_read_latency)).rjust(3, ' ')),
                get_val3_ptr(int(nvme_write_iops / elapsed_time)),
                #get_val3_ptr(int((nvme_write_sectors * 512) / (1024 * 1024) / elapsed_time)),
                get_color_pct(100, 1000, 10 * nvme_write_latency, get_val3_ptr(int(10 * nvme_write_latency)).rjust(3, ' ')),
                get_color_pct(10, 100, int(1000 * non_zero_recv / (total_tcp_conns + 1)), get_val3_ptr(int(1000 * non_zero_recv / (total_tcp_conns + 1))).rjust(3, ' ')), 
                get_color_pct(2097152, 20971520, sock_recv_buf, get_byte_ptr(sock_recv_buf).rjust(4, ' ')),
                get_color_pct(10, 100, int(1000 * non_zero_send / (total_tcp_conns + 1)), get_val3_ptr(int(1000 * non_zero_send / (total_tcp_conns + 1))).rjust(3, ' ')),
                get_color_pct(20971520, 209715200, sock_send_buf, get_byte_ptr(sock_send_buf).rjust(4, ' ')),
                get_val4_ptr(total_tcp_conns),
                get_jiltertime(trans_wait_time, cpuhz), get_jiltertime(trans_wait_maxt, cpuhz), get_jiltertime(probe_wait_time, cpuhz),
                get_val4_ptr(int(out_delta/elapsed_time)), get_byte_ptr(int(nic_tx_byte/elapsed_time)),
                get_val4_ptr(int(in_delta/elapsed_time)), get_byte_ptr(int(nic_rx_byte/elapsed_time)),
                get_val3_ptr(int(total_retransm/elapsed_time)), get_pct_str(total_retransm, total_retransm + orig_datasent),
                get_val3_ptr(int(total_retransfail/elapsed_time)), get_pct_str(total_retransfail, out_delta),
                get_val3_ptr(int((timeouts + loss_probes)/elapsed_time)), get_pct_str(timeouts + loss_probes, out_delta),
                get_val3_ptr(int(total_indrop/elapsed_time)), get_pct_str(total_indrop, in_delta),
                get_val3_ptr(int(nic_rx_drop/elapsed_time)), get_val3_ptr(nic_rx_errs), get_pct_str(nic_rx_drop, nic_rx_pkts),
                get_val3_ptr(int((ofo_queue+sack_reorder)/elapsed_time)), get_pct_str(ofo_queue+sack_reorder, in_delta),
                get_val3_ptr(int((to_zero_win + from_zero_win)/elapsed_time)),
                get_val3_ptr(int(want_zero_win/elapsed_time))
            ))

            prev = curr
            prev_nvme = curr_nvme
            prev_cpus = curr_cpus

    except KeyboardInterrupt:
        pass
    finally:
        close_upi_counters(perf_fds)
        lock_handle.close()

if __name__ == "__main__":
    main()

