#!/bin/bash
ns=bench-gpucpd
deadline=$(( $(date +%s) + 2700 ))   # 45 min cap
while [ "$(date +%s)" -lt "$deadline" ]; do
  ra=$(kubectl -n $ns get pod -l app=vllm-a -o jsonpath='{.items[0].status.containerStatuses[0].ready}' 2>/dev/null)
  rb=$(kubectl -n $ns get pod -l app=vllm-b -o jsonpath='{.items[0].status.containerStatuses[0].ready}' 2>/dev/null)
  ca=$(kubectl -n $ns get pod -l app=vllm-a -o jsonpath='{.items[0].status.containerStatuses[0].restartCount}' 2>/dev/null)
  cb=$(kubectl -n $ns get pod -l app=vllm-b -o jsonpath='{.items[0].status.containerStatuses[0].restartCount}' 2>/dev/null)
  echo "$(date +%H:%M:%S) A:ready=$ra,restarts=$ca  B:ready=$rb,restarts=$cb"
  if [ "$ra" = "true" ] && [ "$rb" = "true" ]; then echo "BOTH_READY"; exit 0; fi
  if [ "${ca:-0}" -ge 3 ] 2>/dev/null || [ "${cb:-0}" -ge 3 ] 2>/dev/null; then echo "CRASH_LOOP"; exit 2; fi
  sleep 20
done
echo "TIMEOUT"; exit 1
