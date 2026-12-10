Training runs (threshold learned here): d50_s1, d200_s1, d50_s2, d200_s2, d50_s3, d200_s3
Test runs (never used for learning): d50_s4, d200_s4, d50_s5, d200_s5

| Kind | Learned threshold | Precision | Recall | F1 | False alarm seconds | Mean delay to first alarm [s] |
|---|---|---|---|---|---|---|
| duplicate | 2 | 0.95 | 0.93 | 0.94 | 4 | 0.4 |
| backwards | 2 | 1.00 | 0.90 | 0.95 | 0 | 0.3 |
| failstreak | 2 | 1.00 | 0.80 | 0.89 | 0 | 0.0 |

Episodes found on the test runs, by strength (an episode is found if there is an alarm during it or in the 2 seconds after):

| Kind | Strength | Episodes | Found |
|---|---|---|---|
| duplicate | 1 | 4 | 4 |
| duplicate | 3 | 4 | 4 |
| duplicate | 10 | 4 | 4 |
| backwards | 1 | 4 | 4 |
| backwards | 3 | 4 | 4 |
| backwards | 10 | 4 | 4 |
| failstreak | 2 | 4 | 4 |
| failstreak | 3 | 4 | 4 |
| failstreak | 5 | 4 | 4 |
