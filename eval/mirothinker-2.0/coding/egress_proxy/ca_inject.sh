# Install the local egress proxy CA certificate into the container's trust store.
set +e
CA=/usr/local/share/ca-certificates/local-gateway-root.crt
mkdir -p /usr/local/share/ca-certificates
SRC=${1:-/tmp/.lgw-ca.crt}
cp "$SRC" "$CA" && rm -f "$SRC" 2>/dev/null
chmod 644 "$CA"
MARK=$(sed -n 2p "$CA")
command -v update-ca-certificates >/dev/null 2>&1 && update-ca-certificates >/dev/null 2>&1
sys=""; seen=" "; n_sys=0
for b in /etc/ssl/certs/ca-certificates.crt /etc/pki/tls/certs/ca-bundle.crt /etc/ssl/ca-bundle.pem \
         /etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem /etc/ssl/cert.pem; do
  [ -f "$b" ] || continue
  r=$(readlink -f "$b")
  case "$seen" in *" $r "*) continue;; esac
  seen="$seen$r "
  [ -z "$sys" ] && sys=$r
  grep -qF "$MARK" "$r" || { printf '\n' >> "$r"; cat "$CA" >> "$r"; }
  n_sys=$((n_sys+1))
done
if command -v openssl >/dev/null 2>&1 && [ -d /etc/ssl/certs ]; then
  ln -sf "$CA" "/etc/ssl/certs/$(openssl x509 -hash -noout -in "$CA").0" 2>/dev/null
fi
n_certifi=0; first_certifi=""
for f in $(find / -xdev \( -path /proc -o -path /sys -o -path /dev \) -prune -o -type f -name cacert.pem -print 2>/dev/null); do
  [ -z "$first_certifi" ] && first_certifi=$f
  grep -qF "$MARK" "$f" || { printf '\n' >> "$f"; cat "$CA" >> "$f"; }
  n_certifi=$((n_certifi+1))
done
n_java=0
for k in $(find / -xdev \( -path /proc -o -path /sys -o -path /dev \) -prune -o -type f -name cacerts -path '*security*' -print 2>/dev/null); do
  kt="$(dirname "$(dirname "$(dirname "$k")")")/bin/keytool"
  [ -x "$kt" ] || kt=$(command -v keytool)
  [ -n "$kt" ] && "$kt" -importcert -noprompt -keystore "$k" -storepass changeit -alias local-gateway-root \
      -file "$CA" >/dev/null 2>&1 && n_java=$((n_java+1))
done
B=/etc/ssl/local-ca-bundle.pem
mkdir -p /etc/ssl
if [ -n "$sys" ]; then cp "$sys" "$B"; src=system
elif [ -n "$first_certifi" ]; then cp "$first_certifi" "$B"; src=certifi
else ln -sfn /etc/ssl/certs/ca-certificates.crt "$B"; src=none-link; fi
if [ "$src" != none-link ]; then
  grep -qF "$MARK" "$B" || { printf '\n' >> "$B"; cat "$CA" >> "$B"; }
  chmod 644 "$B"
fi
echo "EHUB_CA sys=${sys:-none} n_sys=$n_sys n_certifi=$n_certifi n_java=$n_java bundle_src=$src"
