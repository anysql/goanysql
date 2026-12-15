#!/usr/bin/env python3
import os
import subprocess
import sys
import time

STEP_GB = 100
SLEEP_SEC = 1

def get_nvme_mounts():
    nvme_mounts = []
    with open("/proc/mounts", "r", encoding="utf-8") as f:
        for line in f:
            parts = line.split()
            device, mount_point = parts[0], parts[1]
            if device.startswith("/dev/nvme"):
                # Decode escaped characters (e.g., spaces represented as \040)
                mount_point = mount_point.encode("utf-8").decode("unicode_escape")
                nvme_mounts.append((device, mount_point))
    return nvme_mounts

def fstrim_mount(mount_point):
    if not os.path.ismount(mount_point):
        print(f"Error: '{mount_point}' is not a valid mount point.")
        return

    # Calculate total filesystem size in bytes
    stat = os.statvfs(mount_point)
    total_bytes = stat.f_blocks * stat.f_frsize
    step_bytes = STEP_GB * (1024 ** 3)  # 500 GiB in bytes
    offset = 0

    total_gb = total_bytes / (1024 ** 3)
    print(f"Starting chunked fstrim on {mount_point} (Total size: {total_gb:.2f} GB)")
    print(f"Step size: {STEP_GB} GB | Pause between chunks: {SLEEP_SEC}s")
    print("-" * 60)

    while offset < total_bytes:
        offset_gb = offset / (1024 ** 3)
        print(f"Trimming {STEP_GB} GB starting at offset {offset_gb:.2f} GB...")

        cmd = [
            "fstrim",
            "-v",
            "-m",
            "0",
            "-o", str(offset),
            "-l", str(step_bytes),
            mount_point
        ]

        try:
            result = subprocess.run(cmd, check=True, text=True, capture_output=True)
            if result.stdout.strip():
                print(f"  -> {result.stdout.strip()}")
        except subprocess.CalledProcessError as e:
            print(f"Error executing fstrim at offset {offset}: {e.stderr.strip()}")
            sys.exit(1)

        offset += step_bytes

        if offset < total_bytes:
            time.sleep(SLEEP_SEC)

    print("-" * 60)
    print(f"Completed trimming {mount_point}.")

def main():
    if os.geteuid() != 0:
        print("Error: Please run this script with sudo or as root.")
        sys.exit(1)

    nvme_mounts = get_nvme_mounts()
    for dev, path in get_nvme_mounts():
        fstrim_mount(path)

if __name__ == "__main__":
    main()

