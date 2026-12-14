#!/usr/bin/env bash
# Copy a YouTube cookies.txt (Netscape format) to one or more Pis.
# No restart needed: the agent reads the file on every yt-dlp call.
#
# Usage:
#   ./scripts/push-youtube-cookies.sh COOKIES_FILE user@host [user@host ...]
#   ./scripts/push-youtube-cookies.sh COOKIES_FILE -f hosts.txt     # one user@host per line
#
# Example:
#   ./scripts/push-youtube-cookies.sh ~/Downloads/youtube.com_cookies.txt pi@music-agent-01 pi@music-agent-02
#
# Export the cookies from a DEDICATED Google account (not a personal one), in a private
# window, then close the window without signing out — see RPI_SETUP.md.
set -euo pipefail

COOKIES="${1:-}"
shift || true
if [[ -z "$COOKIES" || ! -f "$COOKIES" ]]; then
  echo "Usage: $0 COOKIES_FILE user@host [user@host ...] | -f hosts.txt"
  exit 1
fi

if ! head -1 "$COOKIES" | grep -q '^# \(Netscape \)\?HTTP Cookie File'; then
  echo "ERROR: $COOKIES is not a Netscape cookies.txt (first line must be '# Netscape HTTP Cookie File')."
  exit 1
fi
if ! grep -q -e LOGIN_INFO -e SAPISID "$COOKIES"; then
  echo "ERROR: no LOGIN_INFO/SAPISID in $COOKIES — the account was not signed in when exporting."
  exit 1
fi

HOSTS=()
if [[ "${1:-}" == "-f" ]]; then
  [[ -f "${2:-}" ]] || { echo "ERROR: hosts file not found: ${2:-}"; exit 1; }
  while IFS= read -r line; do
    line="${line%%#*}"; line="$(echo "$line" | xargs)"
    [[ -n "$line" ]] && HOSTS+=("$line")
  done < "$2"
else
  HOSTS=("$@")
fi
[[ ${#HOSTS[@]} -gt 0 ]] || { echo "ERROR: no hosts given"; exit 1; }

# accept-new: a Pi this computer never saw is trusted on first contact (as answering
# "yes" would), but a CHANGED host key still fails. BatchMode cannot ask the question.
SSH_OPTS=(-o ConnectTimeout=10 -o BatchMode=yes -o StrictHostKeyChecking=accept-new)

ok=0; failed=()
for host in "${HOSTS[@]}"; do
  echo "==> $host"
  if ssh "${SSH_OPTS[@]}" "$host" 'mkdir -p ~/.soundops_agent && chmod 700 ~/.soundops_agent' \
    && scp -q "${SSH_OPTS[@]}" "$COOKIES" "$host:.soundops_agent/youtube.cookies.txt" \
    && ssh "${SSH_OPTS[@]}" "$host" 'chmod 600 ~/.soundops_agent/youtube.cookies.txt'; then
    echo "    cookies installed"
    ok=$((ok + 1))
  else
    echo "    FAILED"
    failed+=("$host")
  fi
done

echo
echo "Done: $ok/${#HOSTS[@]} succeeded."
if [[ ${#failed[@]} -gt 0 ]]; then
  echo "Failed: ${failed[*]}"
  exit 1
fi
