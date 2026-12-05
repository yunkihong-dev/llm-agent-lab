#!/bin/sh
# 로컬 개발용 인증서: 작은 CA를 만들고, 그 CA로 localhost 서버 인증서를 서명한다.
# 클라이언트는 ca.crt만 믿으면 된다 (curl --cacert, httpx verify=).
set -e
D="$(cd "$(dirname "$0")" && pwd)/certs"
mkdir -p "$D"; cd "$D"
[ -f server.crt ] && exit 0
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=llm-platform dev CA" \
  -keyout ca.key -out ca.crt 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=localhost" -keyout server.key -out server.csr 2>/dev/null
printf "subjectAltName=DNS:localhost,IP:127.0.0.1\nextendedKeyUsage=serverAuth\n" > ext.cnf
openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial -days 825 \
  -extfile ext.cnf -out server.crt 2>/dev/null
rm -f server.csr ext.cnf ca.srl
chmod 644 server.key   # 컨테이너의 envoy 사용자가 읽을 수 있게 (로컬 개발 한정)
echo "certs in $D"
