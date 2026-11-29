5 symbols x 5040 bars on Apple M4 (macOS-27.0.1-arm64-arm-64bit-Mach-O), Python 3.13.12; backtrader 1.9.78.125 (numpy 2.2.4, pandas 2.3.1, best of 3), Tradewind 0.0.2 @ 59e5b4b (numpy 2.2.4, pandas 2.3.1, best of 9)

Memory: resident MB the runs added over the input bars / peak of the process (one process per scenario).

| scenario | backtrader µs | Tradewind µs | speed-up | backtrader MB | Tradewind MB | runs equal |
|---|---|---|---|---|---|---|
| `idle` | 32.98 | 0.431 | ×76.4 | +2 / 123 | +4 / 110 | identical, 5032 bars |
| `reader` | 33.92 | 0.585 | ×58.0 | +2 / 124 | +6 / 112 | identical, 5032 bars |
| `rebalance` | 35.81 | 3.207 | ×11.2 | +12 / 134 | +6 / 114 | ≤ 1e-9 (2252 of 5032 values differ in the last bits, worst 3.7e-16; cash identical at every bar) |
| `notified` | 35.95 | 3.267 | ×11.0 | +13 / 131 | +6 / 113 | ≤ 1e-9 (2252 of 5032 values differ in the last bits, worst 3.7e-16; cash identical at every bar) |
| `indicators` | 40.20 | 3.176 | ×12.7 | +11 / 132 | +6 / 109 | ≤ 1e-9 (77 of 5013 values differ in the last bits, worst 2.2e-16; cash identical at every bar) |
| `daily` | 72.90 | 12.803 | ×5.7 | +151 / 272 | +35 / 139 | ≤ 1e-9 (2112 of 5032 values differ in the last bits, worst 3.9e-16; cash identical at every bar) |
