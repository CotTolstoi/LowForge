# Benchmark task: decimal-safe cart totals

Fix `src/cart.py` so the existing `total_cents(items)` API uses decimal arithmetic for prices provided as strings or integers. Sum each price times its quantity exactly, then round the final amount to cents using conventional half-up rounding. Reject a missing, non-finite, or negative price and reject a non-positive or non-integer quantity with `ValueError`. Preserve support for numeric integer prices and the public function name. Run the independent tests in `tests/`.

Acceptance: all tests pass; the public API remains `total_cents(items)`; no third-party dependency is added.
