#!/bin/sh
# Connection check for the iTHX-SD on a Mac.
# Usage:  sh net_check.sh            (uses 192.168.1.200)
#         sh net_check.sh 192.168.1.50
# Writes data/net_check.txt beside this script.

HOST="${1:-192.168.1.200}"
DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$DIR/data"
OUT="$DIR/data/net_check.txt"

{
  echo "--- $(date)  checking $HOST ---"
  echo
  echo "== Addresses on this Mac (interface, address, mask)"
  ifconfig | awk '/^[a-z]/{i=$1} /inet /{print i, $2, $4}'
  echo
  echo "== Network adapters"
  networksetup -listallhardwareports | grep -v "Ethernet Address"
  echo
  echo "== Which adapter macOS would use to reach the unit"
  route -n get "$HOST" 2>&1 | grep -E "interface|gateway|destination"
  echo
  echo "== Ping"
  ping -c 3 -t 5 "$HOST" 2>&1 | tail -4
  echo
  echo "== Did the unit answer at the cable level (arp)"
  arp -n "$HOST" 2>&1
  echo
  echo "== Web page port 80"
  nc -z -G 3 "$HOST" 80 2>&1; echo "exit code $?"
  echo "== Command port 2000"
  nc -z -G 3 "$HOST" 2000 2>&1; echo "exit code $?"
  echo
  echo "== VPN tunnels"
  ifconfig | grep -E "^(utun|ipsec|ppp)[0-9]*:" | awk '{print $1}'
  scutil --nc list 2>&1
  echo
} > "$OUT" 2>&1

echo "Saved to $OUT"
tail -30 "$OUT"
