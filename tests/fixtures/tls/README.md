# Test TLS certificates

Throwaway certificates for `tests/test_doctor.py`. They protect nothing: the keys are
public on purpose, and only the fake servers in the tests use them.

- `ca.pem`: the test CA. Tests point `SSL_CERT_FILE` at it.
- `localhost.pem` / `localhost.key`: a server certificate for `localhost`, signed by the CA.
- `other.pem` / `other.key`: a server certificate for `other.test`, signed by the CA, used to
  check that doctor rejects a certificate that is not valid for the Taiga host name.

They are valid for 100 years. To regenerate them, run in this directory:

```sh
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.pem -days 36500 \
    -subj "/CN=dv doctor test CA" -addext "basicConstraints=critical,CA:TRUE" \
    -addext "keyUsage=critical,keyCertSign,cRLSign"
for name in localhost:localhost other:other.test; do
    file=${name%%:*}; host=${name#*:}
    openssl req -newkey rsa:2048 -nodes -keyout "$file.key" -out "$file.csr" -subj "/CN=$host"
    printf 'subjectAltName=DNS:%s\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n' "$host" > "$file.ext"
    openssl x509 -req -in "$file.csr" -CA ca.pem -CAkey ca.key -CAcreateserial -days 36500 \
        -extfile "$file.ext" -out "$file.pem"
    rm "$file.csr" "$file.ext"
done
rm -f ca.key ca.srl
```
