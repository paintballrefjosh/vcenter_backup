#!/bin/sh
# Prepares HTTPS before nginx starts, and once a day looks for a new certificate.
#
# A certificate mounted at /etc/nginx/ssl is used as it is. Without one, this
# makes its own and keeps it in the volume at /etc/nginx/tls.
set -eu

OWN=/etc/nginx/ssl
MADE=/etc/nginx/tls
ACTIVE=/etc/nginx/active

names() {
    echo "localhost,127.0.0.1,${TLS_NAMES:-}" | tr ', ' '\n\n' | sed '/^$/d' | awk '!seen[$0]++'
}

make_certificate() {
    mkdir -p "$MADE"
    wanted=$(names)
    if [ -s "$MADE/cert.pem" ] && [ -s "$MADE/key.pem" ] && [ "$(cat "$MADE/names" 2>/dev/null)" = "$wanted" ] \
        && openssl x509 -in "$MADE/cert.pem" -noout -checkend 2592000 >/dev/null; then
        return
    fi
    alt=$(echo "$wanted" | while read -r n; do
        case "$n" in
            *:* | *[!0-9.]*) case "$n" in *:*) echo "IP:$n" ;; *) echo "DNS:$n" ;; esac ;;
            *) echo "IP:$n" ;;
        esac
    done | paste -sd, -)
    # The first name you gave is what browsers and the certificate list show.
    # Apple devices accept at most 825 days.
    shown=$(echo "$wanted" | sed -n '3p')
    (umask 077; openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 800 \
        -subj "/O=vCenter Backup Manager/CN=$(echo "${shown:-localhost}" | cut -c1-64)" \
        -addext "subjectAltName=$alt" -addext "basicConstraints=critical,CA:FALSE" \
        -addext "keyUsage=critical,digitalSignature" -addext "extendedKeyUsage=serverAuth" \
        -keyout "$MADE/key.new" -out "$MADE/cert.new" 2>/dev/null)
    mv "$MADE/key.new" "$MADE/key.pem"
    mv "$MADE/cert.new" "$MADE/cert.pem"
    echo "$wanted" > "$MADE/names"
    echo "https.sh: made a certificate for $(echo "$wanted" | paste -sd' ' -)"
}

choose() {
    if [ -s "$OWN/cert.pem" ] && [ -s "$OWN/key.pem" ]; then
        from=$OWN
    else
        make_certificate
        from=$MADE
    fi
    mkdir -p "$ACTIVE"
    ln -sf "$from/cert.pem" "$ACTIVE/cert.pem"
    ln -sf "$from/key.pem" "$ACTIVE/key.pem"
}

choose
openssl x509 -in "$ACTIVE/cert.pem" -noout -fingerprint -sha256 -enddate | sed 's/^/https.sh: /'

# Plain HTTP only leads to HTTPS, unless a proxy in front already did that part.
# Temporary (307), so that browsers don't remember it when it is turned off.
if [ "${HTTPS_REDIRECT:-true}" = false ]; then
    : > /etc/nginx/redirect.conf
else
    port=":${HTTPS_PORT:-443}"
    [ "$port" = ":443" ] && port=
    cat > /etc/nginx/redirect.conf <<EOF
if (\$http_x_forwarded_proto != https) {
    return 307 https://\$host$port\$request_uri;
}
EOF
fi

(
    old=$(cksum < "$ACTIVE/cert.pem")
    while sleep 86400; do
        choose || continue
        new=$(cksum < "$ACTIVE/cert.pem")
        if [ "$new" != "$old" ] && nginx -t 2>/dev/null; then
            nginx -s reload && old=$new && echo "https.sh: using the new certificate"
        fi
    done
) &
