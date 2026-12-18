import time
import sys
import random
import os
import argparse
import fcntl
import signal
import subprocess
from pathlib import Path

def acquire_runlock(lock_path="/tmp/myfstrim.lock"):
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

def get_nvme_mounts():
    nvme_mounts = []
    with open("/proc/mounts", "r", encoding="utf-8") as f:
        for line in f:
            parts = line.split()
            device, mount_point, fstype = parts[0], parts[1], parts[2]
            if device.startswith("/dev/nvme") and fstype in ["xfs", "ext4"]:
                # Decode escaped characters (e.g., spaces represented as \040)
                mount_point = mount_point.encode("utf-8").decode("unicode_escape")
                nvme_mounts.append(mount_point)
    return nvme_mounts

def fstrim_mount(mount_point, minkb):
    if os.path.ismount(mount_point):
        # Calculate total filesystem size in bytes
        stat = os.statvfs(mount_point)
        total_bytes = stat.f_blocks * stat.f_frsize
        step_bytes = 100 * (1024 ** 3)  # 500 GiB in bytes
        offset = 0
        while offset < total_bytes:
            cmd = ["ionice", "-c", "3", "fstrim", "--quiet-unsupported", "-m", str(minkb), "-o", str(offset), "-l", str(step_bytes), mount_point]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
            offset += step_bytes
            if offset < total_bytes:
                time.sleep(random.uniform(0.25, 0.75))

def main():
    parser = argparse.ArgumentParser(
        description="FSTrim Command Line Arguments."
    )

    parser.add_argument(
        "-i", "--interval",
        type=int,
        default=28800,
        help="Interval in seconds (default: 28800)"
    )

    parser.add_argument(
        "-l", "--log",
        type=str,
        default=None,
        help="Output log file"
    )

    parser.add_argument(
        "--worker",
        action="store_true",
        help=argparse.SUPPRESS
    )

    args = parser.parse_args()

    lock_handle = acquire_runlock("/tmp/myfstrim.lock")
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

    if args.interval < 600:
        args.interval = 600

    start_time = time.time()
    fstrim_time = time.time()
    autoload_path = os.path.abspath(__file__)
    autoload_mtime = os.path.getmtime(autoload_path)
    suspend_file_path = Path("myfstrim.suspend")
    stop_file_path = Path("myfstrim.stop")

    try:
        while True:
            current_mtime = os.path.getmtime(autoload_path)
            if current_mtime != autoload_mtime:
                autoload_mtime = current_mtime
                os.environ["PYTHONUNBUFFERED"] = "1"
                sys.stdout.flush()
                sys.stderr.flush()
                lock_handle.close()
                os.execv(sys.executable, [sys.executable] + sys.argv)

            start_time = time.time()
            wait_time = random.randint(args.interval, int(1.2 * args.interval))
            while time.time() - start_time < wait_time:
                time.sleep(10)
                if stop_file_path.is_file():
                    break
            start_time = time.time()

            timestamp = time.strftime("%Y-%m-%dT%H:%M:%S")
            if stop_file_path.is_file():
                stop_file_path.unlink(missing_ok=True)
                break
            if suspend_file_path.is_file():
                print(f"{timestamp} fstrim suspended")
                continue

            runcmd_time = time.time()
            nvme_mounts = get_nvme_mounts()
            if runcmd_time - fstrim_time < 7 * 24 * 3600:
                for path in get_nvme_mounts():
                    try:
                        fstrim_mount(path, 1024 * 1024)
                        elapsed_time = round(time.time() - runcmd_time, 3)
                        print(f"{timestamp} fast fstrim {path} done in {elapsed_time} seconds")
                    except subprocess.CalledProcessError as e:
                        print(f"{timestamp} fast fstrim {path} failed: {e}")
                    except FileNotFoundError as e:
                        print(f"{timestamp} fast fstrim {path} failed: {e}")
            else:
                for path in get_nvme_mounts():
                    try:
                        fstrim_mount(path, 256 * 1024)
                        fstrim_time = runcmd_time
                        elapsed_time = round(time.time() - runcmd_time, 3)
                        print(f"{timestamp} full fstrim {path} done in {elapsed_time} seconds")
                    except subprocess.CalledProcessError as e:
                        print(f"{timestamp} full fstrim {path} failed: {e}")
                    except FileNotFoundError as e:
                        print(f"{timestamp} full fstrim {path} failed: {e}")

    except KeyboardInterrupt:
        pass
    finally:
        lock_handle.close()

if __name__ == "__main__":
    main()

