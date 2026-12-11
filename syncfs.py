import time
import sys
import glob
import re
import os
import argparse
import fcntl
import signal
import subprocess
from pathlib import Path

def acquire_runlock(lock_path="/tmp/syncfs.lock"):
  # 必须保持文件句柄在程序运行期间一直打开，否则关闭或被垃圾回收会自动释放锁
  lock_file = open(lock_path, "w")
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


def get_free_memory_pct():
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

def main():
    parser = argparse.ArgumentParser(
        description="SyncFS Command Line Arguments."
    )

    parser.add_argument(
        "-i", "--interval",
        type=int,
        default=20,
        help="Interval in seconds (default: 20)"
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
        "-d", "--drop",
        type=int,
        default=600,
        help="Interval in seconds of drop cache (default: 600)"
    )

    parser.add_argument(
        "--worker",
        action="store_true",
        help=argparse.SUPPRESS
    )

    args = parser.parse_args()

    lock_handle = acquire_runlock("/tmp/syncfs.lock")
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

    if args.interval < 10:
        args.interval = 10
    if args.drop < 300:
        args.drop = 300

    loop_count = 0
    start_time = time.time()
    syncfs_time = start_time
    autoload_path = os.path.abspath(__file__)
    autoload_mtime = os.path.getmtime(autoload_path)
    suspend_file_path = Path("syncfs.suspend")
    stop_file_path = Path("syncfs.stop")

    try:
        subprocess.run(["sysctl", "-w", "vm.drop_caches=4"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    except subprocess.CalledProcessError:
        pass
    except FileNotFoundError:
        pass

    try:
        while args.count <= 0 or loop_count < args.count:
            current_mtime = os.path.getmtime(autoload_path)
            if current_mtime != autoload_mtime:
                autoload_mtime = current_mtime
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
            start_time = time.time()
            loop_count += 1

            timestamp = time.strftime("%Y-%m-%dT%H:%M:%S")
            if stop_file_path.is_file():
                stop_file_path.unlink(missing_ok=True)
                break
            if suspend_file_path.is_file():
                print(f"{timestamp} sync and drop cache suspended")
                continue

            runcmd_time = time.time()
            try:
                subprocess.run(["sync"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                elapsed_time = round(time.time() - runcmd_time, 3) 
                print(f"{timestamp} sync done in {elapsed_time} seconds")
            except subprocess.CalledProcessError as e:
                print(f"{timestamp} sync failed: {e}")
            except FileNotFoundError as e:
                print(f"{timestamp} sync failed: {e}")

            min_free_pct = get_free_memory_pct()
            timestamp = time.strftime("%Y-%m-%dT%H:%M:%S")
            runcmd_time = time.time()
            if min_free_pct < 20 or runcmd_time - syncfs_time > args.drop:
                try:
                    subprocess.run(["sysctl", "-w", "vm.drop_caches=1"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                    elapsed_time = round(time.time() - runcmd_time, 3)
                    syncfs_time = runcmd_time
                    print(f"{timestamp} drop cache done in {elapsed_time} seconds")
                except subprocess.CalledProcessError as e:
                    print(f"{timestamp} drop cache failed: {e}")
                except FileNotFoundError:
                    print(f"{timestamp} drop cache failed: {e}")

    except KeyboardInterrupt:
        pass
    finally:
        lock_handle.close()

if __name__ == "__main__":
    main()

