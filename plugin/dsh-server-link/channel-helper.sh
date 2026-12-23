set -u
MAX=${DSH_CH_MAX_OUTPUT:-4194304}
boot=$(cat /proc/sys/kernel/random/boot_id 2>/dev/null || echo unknown)
start_ticks() {
  awk -F')' '{n=split($2,a," "); print a[20]}' "/proc/$1/stat" 2>/dev/null || true
}
while IFS= read -r line; do
  [ -z "$line" ] && continue
  case "$line" in
    PING) printf "PONG\n" ;;
    RUN\ *)
      rest=${line#RUN }
      id=${rest%% *}
      b64=${rest#* }
      case "$id" in
        ''|*[!A-Za-z0-9._-]*) printf "BAD %s\n" "$id"; continue ;;
      esac
      f="/tmp/dsh-ch-$id.sh"; o="/tmp/dsh-ch-$id.out"; e="/tmp/dsh-ch-$id.err"
      if ! printf %s "$b64" | base64 -d > "$f"; then printf "BAD %s\n" "$id"; continue; fi
      setsid bash "$f" > "$o" 2> "$e" < /dev/null &
      p=$!
      st=$(start_ticks "$p")
      [ -n "$st" ] || st=-
      printf "PID %s %s %s %s\n" "$id" "$p" "$st" "$boot"
      wait "$p"; rc=$?
      osz=$(wc -c < "$o" 2>/dev/null || echo 0); esz=$(wc -c < "$e" 2>/dev/null || echo 0)
      tr=F; [ "$osz" -gt "$MAX" ] && tr=T; [ "$esz" -gt "$MAX" ] && tr=T
      head -c "$MAX" "$o" | base64 -w0 > "$o.b64"
      head -c "$MAX" "$e" | base64 -w0 > "$e.b64"
      ob=$(wc -c < "$o.b64"); eb=$(wc -c < "$e.b64")
      printf "DONE %s %s %s %s %s\n" "$id" "$rc" "$ob" "$eb" "$tr"
      cat "$o.b64"; printf "\n"
      cat "$e.b64"; printf "\n"
      rm -f "$f" "$o" "$e" "$o.b64" "$e.b64"
      ;;
  esac
done
