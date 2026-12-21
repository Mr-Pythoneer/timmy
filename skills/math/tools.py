"""calc: exact arithmetic for the math skill (Tier 0).

A small AST evaluator over ``decimal.Decimal``, so 12.50 + 7.25 is 19.75, not
19.749999…. It never calls ``eval``. Allowed: numbers, ``+ - * / // % **``,
parentheses, unary signs, list/tuple literals (for ``sum([…])``) and the
functions ``round abs min max sum sqrt``. Everything else (names, attributes,
subscripts, comparisons, lambdas, strings, keywords other than ``ndigits``) is
refused. Limits: 500 characters, 300 syntax nodes, exponents up to 10,000 and
results up to about 10^9999.
"""
from __future__ import annotations

import ast
import decimal
import math
from decimal import Decimal

from timmy_core.tools.base import Tier, Tool, ToolContext, ToolResult, params, short

MAX_LEN = 500
MAX_NODES = 300
MAX_EXP = 10_000
CTX = decimal.Context(prec=40, Emax=9_999, Emin=-9_999,
                      traps=[decimal.Overflow, decimal.InvalidOperation, decimal.DivisionByZero])
SHOW = 15            # significant digits shown for results that don't terminate (1/3)

_REPL = {"×": "*", "÷": "/", "−": "-", "–": "-", "^": "**", "·": "*"}
_FUNCS = {"round", "abs", "min", "max", "sum", "sqrt"}


class CalcError(ValueError):
    pass


def _num(v) -> Decimal:
    if isinstance(v, list):
        raise CalcError("a list can only be used inside sum(), min() or max()")
    return v


def _check_pow(base: Decimal, exp: Decimal) -> None:
    if abs(exp) > MAX_EXP:
        raise CalcError(f"the exponent {exp} is too big (limit {MAX_EXP})")
    if base != 0 and abs(base) != 1:
        digits = float(exp) * math.log10(abs(float(base))) if abs(base) < Decimal("1e300") else float("inf")
        if abs(digits) > 9_999:
            raise CalcError("the result would be too large")


class _Eval:
    def __init__(self) -> None:
        self.nodes = 0

    def __call__(self, node: ast.AST):
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise CalcError("the expression is too long")
        meth = getattr(self, "_" + type(node).__name__, None)
        if meth is None:
            raise CalcError(_refuse(node))
        return meth(node)

    def _Expression(self, n: ast.Expression):
        return self(n.body)

    def _Constant(self, n: ast.Constant):
        if isinstance(n.value, bool) or not isinstance(n.value, (int, float)):
            raise CalcError("only numbers are allowed")
        return CTX.create_decimal(repr(n.value) if isinstance(n.value, float) else n.value)

    def _List(self, n: ast.List):
        return [_num(self(e)) for e in n.elts]

    _Tuple = _List

    def _UnaryOp(self, n: ast.UnaryOp):
        v = _num(self(n.operand))
        if isinstance(n.op, ast.USub):
            return CTX.minus(v)
        if isinstance(n.op, ast.UAdd):
            return CTX.plus(v)
        raise CalcError(_refuse(n))

    def _BinOp(self, n: ast.BinOp):
        a, b = _num(self(n.left)), _num(self(n.right))
        op = type(n.op)
        if op is ast.Add:
            return CTX.add(a, b)
        if op is ast.Sub:
            return CTX.subtract(a, b)
        if op is ast.Mult:
            return CTX.multiply(a, b)
        if op in (ast.Div, ast.FloorDiv, ast.Mod) and b == 0:
            raise CalcError("division by zero")
        if op is ast.Div:
            return CTX.divide(a, b)
        if op is ast.FloorDiv:
            return CTX.divide_int(a, b) if (a >= 0) == (b >= 0) or CTX.remainder(a, b) == 0 \
                else CTX.subtract(CTX.divide_int(a, b), 1)
        if op is ast.Mod:   # Python's sign rule: the result has the divisor's sign
            r = CTX.remainder(a, b)
            return CTX.add(r, b) if r != 0 and (r < 0) != (b < 0) else r
        if op is ast.Pow:
            _check_pow(a, b)
            if a < 0 and b != b.to_integral_value():
                raise CalcError("a negative number can't be raised to a fractional power")
            return CTX.power(a, b)
        raise CalcError(_refuse(n))

    def _Call(self, n: ast.Call):
        if not isinstance(n.func, ast.Name) or n.func.id not in _FUNCS:
            what = n.func.id if isinstance(n.func, ast.Name) else "that"
            raise CalcError(f"{what}() isn't allowed; use round, abs, min, max, sum or sqrt")
        f = n.func.id
        args = [self(a) for a in n.args]
        kw = {}
        for k in n.keywords:
            if f != "round" or k.arg != "ndigits":
                raise CalcError("keyword arguments aren't allowed (except round(x, ndigits=2))")
            kw["ndigits"] = _num(self(k.value))
        if f == "round":
            if not 1 <= len(args) + len(kw) <= 2 or len(args) < 1:
                raise CalcError("round takes a number and optionally the number of decimals")
            x = _num(args[0])
            nd = args[1] if len(args) > 1 else kw.get("ndigits", Decimal(0))
            nd = _num(nd)
            if nd != nd.to_integral_value() or abs(nd) > 50:
                raise CalcError("round's decimals must be a whole number up to 50")
            q = Decimal(1).scaleb(-int(nd))
            return x.quantize(q, rounding=decimal.ROUND_HALF_UP, context=CTX)
        if f == "abs":
            if len(args) != 1:
                raise CalcError("abs takes one number")
            return CTX.abs(_num(args[0]))
        if f == "sqrt":
            if len(args) != 1:
                raise CalcError("sqrt takes one number")
            x = _num(args[0])
            if x < 0:
                raise CalcError("can't take the square root of a negative number")
            return CTX.sqrt(x)
        flat: list[Decimal] = []
        for a in args:
            flat.extend(a if isinstance(a, list) else [a])
        if not flat:
            raise CalcError(f"{f}() needs at least one number")
        if f == "sum":
            total = Decimal(0)
            for x in flat:
                total = CTX.add(total, x)
            return total
        return min(flat) if f == "min" else max(flat)


def _refuse(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return f"names like {node.id!r} aren't allowed: write the numbers themselves"
    if isinstance(node, ast.Attribute):
        return "attribute access isn't allowed"
    if isinstance(node, (ast.Compare, ast.BoolOp)):
        return "comparisons aren't supported; calc only does arithmetic"
    return f"{type(node).__name__} isn't allowed; use numbers, + - * / // % ** and ( )"


def fmt(d: Decimal) -> str:
    if d.is_zero():
        return "0"
    if d == d.to_integral_value() and d.adjusted() < 40:
        return str(d.quantize(Decimal(1), context=CTX))
    exact = d.normalize(CTX)
    if len(exact.as_tuple().digits) > SHOW:
        exact = decimal.Context(prec=SHOW).plus(d).normalize()
    if -20 < exact.adjusted() < 40:
        s = format(exact, "f")
        return s.rstrip("0").rstrip(".") if "." in s else s
    return str(exact)


def calc(expression: str) -> str:
    """Evaluate ``expression``; returns the result as text. Raises CalcError with a plain reason."""
    if not isinstance(expression, str) or not expression.strip():
        raise CalcError("give an expression like 12.5 + 7.25")
    expr = expression.strip()
    if len(expr) > MAX_LEN:
        raise CalcError(f"the expression is over {MAX_LEN} characters")
    for a, b in _REPL.items():
        expr = expr.replace(a, b)
    expr = expr.rstrip("= ")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        raise CalcError("that isn't a valid expression (write it like (12.5 + 7.25) * 3)") from None
    try:
        v = _Eval()(tree)
    except CalcError:
        raise
    except decimal.DivisionByZero:
        raise CalcError("division by zero") from None
    except decimal.Overflow:
        raise CalcError("the result is too large") from None
    except (decimal.InvalidOperation, ArithmeticError, RecursionError) as e:
        raise CalcError(f"can't compute that ({type(e).__name__})") from None
    if isinstance(v, list):
        raise CalcError("the result is a list; wrap it in sum(), min() or max()")
    return fmt(v)


class Calc(Tool):
    name = "calc"
    description = ("Exact arithmetic. + - * / // % ** ( ), round(x, 2), abs, min, max, sum, sqrt. "
                   "Numbers only, no names.")
    category = "skill"
    timeout_s = 5
    output_cap = 2000
    parameters = params({"expression": {"type": "string", "description": "e.g. (12.5 + 7.25) * 3"}},
                        ["expression"])

    def tier_hint(self, args: dict, ctx: ToolContext) -> Tier:
        return Tier.READ

    def plain(self, args: dict) -> str:
        return f"Calculate {short((args or {}).get('expression') or '', 80)}"

    async def _run(self, args: dict, ctx: ToolContext) -> ToolResult:
        expr = str(args["expression"])
        try:
            out = calc(expr)
        except CalcError as e:
            return ToolResult(ok=False, output=f"calc: {e}", data={"error": "calc"})
        return ToolResult(ok=True, output=f"{expr.strip()} = {out}", data={"result": out})
