#!/usr/bin/env bash
# cpu_check.sh - which programs on the FlashArb server use the CPU and memory right now?
# Run on your laptop:  bash cpu_check.sh      (takes about 5 seconds; read-only, changes nothing)
ssh flasharb-us 'echo "CPU cores: $(nproc) | load (1/5/15 min): $(cut -d" " -f1-3 /proc/loadavg)"
echo "--- top programs by CPU (5-second sample) ---"
top -b -d 5 -n 2 | awk "/^top -/{n++} n==2" | sed -n "7,14p" | cut -c1-110
echo "--- per service ---"
for s in flasharb svr-shadow; do
  echo "$s: $(systemctl show $s -p CPUUsageNSec --value | awk "{printf \"%.0f CPU-minutes since start\", \$1/6e10}") | memory $(systemctl show $s -p MemoryCurrent --value | awk "{printf \"%.0f MB\", \$1/1048576}")"
done'
