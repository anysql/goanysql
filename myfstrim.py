import time
import sys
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

def main():
    parser = argparse.ArgumentParser(
        description="FSTrim Command Line Arguments."
    )

    parser.add_argument(
        "-i", "--interval",
        type=int,
        default=600,
        help="Interval in seconds (default: 600)"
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

    if args.interval < 60:
        args.interval = 60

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
            elapsed_time = time.time() - start_time
            if elapsed_time < args.interval/5.0:
                time.sleep(args.interval - elapsed_time)
            else:
                time.sleep(args.interval)
            start_time = time.time()

            timestamp = time.strftime("%Y-%m-%dT%H:%M:%S")
            if stop_file_path.is_file():
                stop_file_path.unlink(missing_ok=True)
                break
            if suspend_file_path.is_file():
                print(f"{timestamp} fstrim suspended")
                continue

            runcmd_time = time.time()
            if runcmd_time - fstrim_time <= 24 * 3600:
                try:
                    subprocess.run(["fstrim", "--listed-in", "/etc/fstab:/proc/self/mountinfo", "--quiet-unsupported", "-m", "1024K"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                    elapsed_time = round(time.time() - runcmd_time, 3)
                    print(f"{timestamp} fast fstrim done in {elapsed_time} seconds")
                except subprocess.CalledProcessError as e:
                    print(f"{timestamp} fast fstrim failed: {e}")
                except FileNotFoundError as e:
                    print(f"{timestamp} fast fstrim failed: {e}")

            runcmd_time = time.time()
            if runcmd_time - fstrim_time > 24 * 3600:
                try:
                    subprocess.run(["fstrim", "--listed-in", "/etc/fstab:/proc/self/mountinfo", "--quiet-unsupported", "-m", "64K"],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                    fstrim_time = runcmd_time
                    elapsed_time = round(time.time() - runcmd_time, 3)
                    print(f"{timestamp} full fstrim done in {elapsed_time} seconds")
                except subprocess.CalledProcessError as e:
                    print(f"{timestamp} full fstrim failed: {e}")
                except FileNotFoundError as e:
                    print(f"{timestamp} full fstrim failed: {e}")

    except KeyboardInterrupt:
        pass
    finally:
        lock_handle.close()

if __name__ == "__main__":
    main()

