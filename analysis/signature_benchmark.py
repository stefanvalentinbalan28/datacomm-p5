"""
Extension B (project statement): HMAC vs Ed25519 vs ECDSA (secp256k1).
Cost per message and bytes per message of the three ways to authenticate a sensor message.

    python analysis/signature_benchmark.py [output folder]

What is measured: exactly what the gateway does with one message, on the same kind of message the
sensors send (about 300 bytes of JSON with sorted keys):
    sign    (done by the sensor)    verify  (done by the gateway, for EVERY message)
Each number is the mean time over MESSAGES messages; the whole measurement is repeated REPEATS times
and reported as mean and 95 % confidence interval over the repeats.

The three schemes:
    HMAC-SHA256   one secret key shared by sensor and gateway; tag of 32 bytes.
                  The gateway holds the secret, so it could also forge messages.
    Ed25519       private key on the sensor, public key at the gateway; signature of 64 bytes.
                  The gateway can verify but never forge (what the project uses).
    ECDSA secp256k1  same idea as Ed25519, the curve of Bitcoin and Ethereum (eth_keys library);
                  signature of 65 bytes (r, s and a recovery byte).
"""
import os
import sys
import json
import hmac
import time
import hashlib
import numpy as np
from nacl.signing import SigningKey
from eth_keys import keys

MESSAGES = 2000
REPEATS = 5
T_95 = {1: 12.71, 2: 4.30, 3: 3.18, 4: 2.78, 5: 2.57}
RATE_50 = 118       # messages per second at 50 devices
RATE_200 = 470      # and at 200 devices


def sample_message(i):
    message = {"device_id": f"traffic_{i % 30}", "ts_device": time.time(), "seq": i, "payload": "X" * 200}
    return json.dumps(message, sort_keys=True).encode("utf-8")


def bench_hmac(texts):
    secret = os.urandom(32)
    start = time.perf_counter()
    tags = [hmac.new(secret, text, hashlib.sha256).digest() for text in texts]
    sign_us = (time.perf_counter() - start) / len(texts) * 1e6
    start = time.perf_counter()
    for text, tag in zip(texts, tags):
        hmac.compare_digest(hmac.new(secret, text, hashlib.sha256).digest(), tag)
    verify_us = (time.perf_counter() - start) / len(texts) * 1e6
    return sign_us, verify_us, len(tags[0])


def bench_ed25519(texts):
    signing_key = SigningKey(os.urandom(32))
    verify_key = signing_key.verify_key
    start = time.perf_counter()
    signatures = [signing_key.sign(text).signature for text in texts]
    sign_us = (time.perf_counter() - start) / len(texts) * 1e6
    start = time.perf_counter()
    for text, signature in zip(texts, signatures):
        verify_key.verify(text, signature)
    verify_us = (time.perf_counter() - start) / len(texts) * 1e6
    return sign_us, verify_us, len(signatures[0])


def bench_ecdsa(texts):
    private_key = keys.PrivateKey(os.urandom(32))
    public_key = private_key.public_key
    hashes = [hashlib.sha256(text).digest() for text in texts]
    start = time.perf_counter()
    signatures = [private_key.sign_msg_hash(h) for h in hashes]
    sign_us = (time.perf_counter() - start) / len(texts) * 1e6
    start = time.perf_counter()
    for h, signature in zip(hashes, signatures):
        public_key.verify_msg_hash(h, signature)
    verify_us = (time.perf_counter() - start) / len(texts) * 1e6
    return sign_us, verify_us, len(signatures[0].to_bytes())


def mean_ci(values):
    values = np.array(values)
    ci = T_95.get(len(values) - 1, 2.0) * values.std(ddof=1) / np.sqrt(len(values))
    return values.mean(), ci


def main():
    folder = sys.argv[1] if len(sys.argv) > 1 else "results"
    os.makedirs(folder, exist_ok=True)
    texts = [sample_message(i) for i in range(MESSAGES)]
    message_bytes = int(np.mean([len(t) for t in texts]))

    schemes = [("HMAC-SHA256", bench_hmac, "shared secret"),
               ("Ed25519", bench_ed25519, "public key at the gateway"),
               ("ECDSA secp256k1", bench_ecdsa, "public key at the gateway")]
    for _, function, _ in schemes:
        function(texts[:200])                 # warm-up, not measured

    rows = []
    for name, function, keys_at_gateway in schemes:
        signs, verifies, size = [], [], 0
        for _ in range(REPEATS):
            sign_us, verify_us, size = function(texts)
            signs.append(sign_us)
            verifies.append(verify_us)
        sign_mean, sign_ci = mean_ci(signs)
        verify_mean, verify_ci = mean_ci(verifies)
        rows.append({"scheme": name, "key_at_gateway": keys_at_gateway,
                     "sign_us": sign_mean, "sign_ci": sign_ci, "verify_us": verify_mean, "verify_ci": verify_ci,
                     "signature_bytes": size, "signature_hex_chars": 2 * size,
                     "can_gateway_forge": "yes" if name.startswith("HMAC") else "no",
                     "cpu_percent_50": verify_mean * RATE_50 / 1e6 * 100,
                     "cpu_percent_200": verify_mean * RATE_200 / 1e6 * 100})

    lines = [f"Message: {message_bytes} bytes of JSON. {MESSAGES} messages per repeat, {REPEATS} repeats, mean ± 95 % CI.",
             "",
             "| Scheme | Sign [µs] | Verify at the gateway [µs] | Signature [bytes] | Gateway CPU for verification, 118 msg/s | 470 msg/s | Can the gateway forge messages? |",
             "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['scheme']} | {r['sign_us']:.1f} ± {r['sign_ci']:.1f} | {r['verify_us']:.1f} ± {r['verify_ci']:.1f} | "
                     f"{r['signature_bytes']} | {r['cpu_percent_50']:.2f} % | {r['cpu_percent_200']:.2f} % | {r['can_gateway_forge']} |")
    text = "\n".join(lines) + "\n"
    with open(f"{folder}/signature_benchmark.md", "w") as f:
        f.write(text)
    with open(f"{folder}/signature_benchmark.json", "w") as f:
        json.dump(rows, f, indent=1)
    print(text)


main()
