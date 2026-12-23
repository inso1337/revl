# The stdlib Int module

`stdlib/int.rvl` holds four small `Int` helpers (issue #4147). They are pure
revl, first-order and not generic, so they run on every tier: py, ts, rust, go,
java and wasm. `tests/test_int_stdlib.py` executes them on each.

`use "stdlib/int.rvl" { int_min, int_max, int_abs, int_clamp }`

| function | type | meaning |
| --- | --- | --- |
| `int_min(a, b)` | `(Int, Int) -> Int` | the smaller of the two; total |
| `int_max(a, b)` | `(Int, Int) -> Int` | the larger of the two; total |
| `int_abs(a)` | `Int -> Int` | the magnitude; faults on the smallest `Int` |
| `int_clamp(x, lo, hi)` | `(Int, Int, Int) -> Int` | `x` held inside `lo..hi`, both ends included; total |

- `int_abs` of the smallest `Int` (-2^63) faults with `revl: Int overflow`,
  because 2^63 is out of range. This is the ordinary rule of
  [arithmetic.md](arithmetic.md); on wasm the fault is a trap without a message.
- `int_clamp` with `lo > hi` answers `hi` for every `x`: it is
  `int_min(int_max(x, lo), hi)`.
