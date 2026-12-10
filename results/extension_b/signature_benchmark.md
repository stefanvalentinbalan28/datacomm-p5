Message: 286 bytes of JSON. 2000 messages per repeat, 5 repeats, mean ± 95 % CI.

| Scheme | Sign [µs] | Verify at the gateway [µs] | Signature [bytes] | Gateway CPU for verification, 118 msg/s | 470 msg/s | Can the gateway forge messages? |
|---|---|---|---|---|---|---|
| HMAC-SHA256 | 2.6 ± 0.1 | 2.8 ± 0.2 | 32 | 0.03 % | 0.13 % | yes |
| Ed25519 | 21.5 ± 0.9 | 53.0 ± 0.6 | 64 | 0.62 % | 2.49 % | no |
| ECDSA secp256k1 | 2179.7 ± 375.2 | 4025.5 ± 491.6 | 65 | 47.50 % | 189.20 % | no |
