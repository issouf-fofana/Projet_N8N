#!/bin/bash
# Surveillance RAM/CPU/swap en direct, pour capturer la preuve d'un pic mémoire
# avant un plantage serveur. Usage :
#   nohup bash Article_commandable/monitor_ressources.sh > /dev/null 2>&1 &
# Puis, une fois le plantage reproduit ou le doute levé, l'arrêter avec :
#   pkill -f monitor_ressources.sh
#
# Log écrit dans Article_commandable/logs/monitor_ressources.log — consultable
# avec `tail -f` pendant que ça tourne, ou relu après coup pour voir l'évolution
# minute par minute jusqu'au moment du crash.

LOG_DIR="$(dirname "$0")/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/monitor_ressources.log"
INTERVAL=10  # secondes entre deux mesures

echo "=== Démarrage monitoring $(date '+%Y-%m-%d %H:%M:%S') (intervalle ${INTERVAL}s) ===" >> "$LOG_FILE"

while true; do
    TS=$(date '+%Y-%m-%d %H:%M:%S')
    MEM=$(free -m | awk '/^Mem:/{printf "mem_used=%dMo mem_free=%dMo", $3, $4}')
    SWAP=$(free -m | awk '/^Swap:/{printf "swap_used=%dMo swap_free=%dMo", $3, $4}')
    LOAD=$(awk '{printf "load1=%s load5=%s load15=%s", $1, $2, $3}' /proc/loadavg)
    TOP5=$(ps aux --sort=-%mem --no-headers | head -5 | awk '{printf "%s(%.1f%%RAM) ", $11, $4}')

    echo "[$TS] $MEM $SWAP $LOAD | top5: $TOP5" >> "$LOG_FILE"

    sleep "$INTERVAL"
done
