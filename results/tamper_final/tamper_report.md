# Tamper test

Batch 6: 7 messages on the chain, proof of one record = 3 hashes = 96 bytes.

| Attack | How it is detected | Result |
|---|---|---|
| Payload changed in flight (after signing) | gateway rejects it: status `invalid_signature` | DETECTED |
| Old, correctly signed message sent again (replay) | gateway rejects it: status `too_old` | DETECTED |
| Stored record changed in InfluxDB | signature no longer valid | DETECTED |
| Stored record changed in InfluxDB | its Merkle proof leads to a root the chain does not know | DETECTED |
| Stored record deleted from InfluxDB | 6 records left, chain says 7 | DETECTED |

The record before the change: signature valid = True, root on chain = True (block 290).
After the deletion, the other records of the batch can still be proven on their own: 5 of 5.

**All attacks detected: True**
