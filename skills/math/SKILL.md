---
name: math
description: "Exact arithmetic with calc. Use for any sum, total, difference, product, average, percentage, tip, discount, unit price, conversion or money amount: add, subtract, multiply, divide, calculate, how much."
license: MIT
metadata:
  timmy:
    python_tools: [tools.Calc]
---
# Math

Never do arithmetic in your head: call `calc` and report its result exactly.

calc takes one expression: numbers, `+ - * / // % **`, parentheses, and `round(x, 2)`, `abs`, `min`, `max`, `sum`, `sqrt`. It works in exact decimals, so money adds up (12.50 + 7.25 = 19.75). No names, units, commas or `%` signs as "percent".

Turn words into an expression first:
- total of several prices: `12.50 + 7.25 + 100 + 3.70`
- 15% of 80: `80 * 15 / 100`
- 80 plus 15% tip, to the cent: `round(80 * 1.15, 2)`
- 20% off 59.99: `round(59.99 * (1 - 20/100), 2)`
- average of 4, 8, 15: `sum([4, 8, 15]) / 3`
- 3 h 25 min in minutes: `3*60 + 25`
- percent change 40 → 50: `(50 - 40) / 40 * 100`

One expression per call. Independent sums can be separate calls in the same turn.
If calc says the expression is invalid, rewrite it (often a stray word or unit) and try once more.
In final_answer give the number with its unit, and put the expression you used in `verified`.
