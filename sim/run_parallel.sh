#!/bin/bash
# Run the whole suite in N parallel QEMU shards (default 4): each shard is `python3 sim/test_sim.py --shard I/N`
# with its own port offset and flash image (see sim/qemu_run.sh). Per-shard output is collected in
# build_sim/parallel/shard<I>.log; a combined summary is printed and the exit code is non-zero if any shard failed.
set -eu
cd "$(dirname "$0")/.."
/usr/bin/python3 sim/test_pcm_ring.py
/usr/bin/python3 sim/test_dma_silence.py
N=${1:-4}
LOGS=build_sim/parallel
mkdir -p "$LOGS"
t0=$(date +%s)
pids=()
for i in $(seq 0 $((N - 1))); do
  echo "=== shard $i/$N starting (log $LOGS/shard$i.log)"
  /usr/bin/python3 sim/test_sim.py --shard $i/$N > "$LOGS/shard$i.log" 2>&1 &
  pids+=($!)
done
fail=0
for i in "${!pids[@]}"; do
  wait "${pids[$i]}" || fail=1
done
echo
for i in $(seq 0 $((N - 1))); do
  total=$(sed -n 's/^  Total elapsed.*: //p' "$LOGS/shard$i.log")
  echo "=== shard $i/$N: ${total:-incomplete (see log)}"
  sed -n '/^=== Summary/,$p' "$LOGS/shard$i.log" | grep -v "^=== Summary" || true
done
echo
echo "Total wall time: $(( $(date +%s) - t0 )) s (N=$N)"
exit $fail
