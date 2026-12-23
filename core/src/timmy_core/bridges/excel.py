"""Microsoft Excel, through its AppleScript dictionary. Works on the workbook in front.

Formulas are checked against a list of ordinary functions, so none can fetch from the web, start a program or read
another file. Saving under a new name would make the copy the open workbook, so save_copy copies the saved file."""
import re
import shutil

from .lib import Bridge, BridgeError, in_path, made, out_path, run

bridge = Bridge("Microsoft Excel", "com.microsoft.Excel", keep_open=True, about="""
workbooks says what is open and names the sheets. read_range reads cells like A1:C10 of the workbook in front, put_cell
fills one cell with a value or a formula. Without a sheet name they use the sheet in front. Nothing is saved by itself.""")

ROWS, COLS = 60, 20
CELL, ROW, HEAD = "\x1f", "\x1e", "\x1d"
_FUNCTIONS = frozenset("""
SUM SUMIF SUMIFS SUMPRODUCT SUMSQ SUBTOTAL AGGREGATE AVERAGE AVERAGEA AVERAGEIF AVERAGEIFS MEDIAN MODE MODE.SNGL COUNT COUNTA
COUNTBLANK COUNTIF COUNTIFS MIN MAX MINA MAXA MINIFS MAXIFS LARGE SMALL RANK RANK.EQ RANK.AVG PERCENTILE PERCENTILE.INC PERCENTILE.EXC
QUARTILE QUARTILE.INC PERCENTRANK STDEV STDEV.S STDEV.P VAR VAR.S VAR.P CORREL SLOPE INTERCEPT RSQ FORECAST FORECAST.LINEAR TREND
FREQUENCY ABS ROUND ROUNDUP ROUNDDOWN MROUND CEILING FLOOR CEILING.MATH FLOOR.MATH INT TRUNC MOD QUOTIENT POWER SQRT EXP LN LOG LOG10
PRODUCT GCD LCM FACT COMBIN PERMUT PI SIN COS TAN ASIN ACOS ATAN ATAN2 RADIANS DEGREES SIGN RAND RANDBETWEEN EVEN ODD
IF IFS IFERROR IFNA AND OR NOT XOR TRUE FALSE SWITCH CHOOSE ISBLANK ISNUMBER ISTEXT ISERROR ISNA ISLOGICAL ISEVEN ISODD NA N
VLOOKUP HLOOKUP XLOOKUP LOOKUP INDEX MATCH XMATCH ROW ROWS COLUMN COLUMNS TRANSPOSE UNIQUE SORT SORTBY FILTER SEQUENCE
LEFT RIGHT MID LEN TRIM CLEAN UPPER LOWER PROPER CONCAT CONCATENATE TEXTJOIN TEXT VALUE FIND SEARCH SUBSTITUTE REPLACE REPT EXACT
CHAR CODE T FIXED DATE DATEVALUE TIME TIMEVALUE TODAY NOW YEAR MONTH DAY HOUR MINUTE SECOND WEEKDAY WEEKNUM ISOWEEKNUM EDATE EOMONTH
DAYS DATEDIF NETWORKDAYS WORKDAY YEARFRAC PMT IPMT PPMT PV FV NPV IRR RATE NPER CONVERT ROMAN ARABIC DEC2BIN BIN2DEC DEC2HEX HEX2DEC
""".split())


def _letters(n: int) -> str:
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _ref(cells: str, *, one: bool = False) -> str:
    ref = str(cells).strip().upper().replace("$", "")
    if not re.fullmatch(r"[A-Z]{1,3}[1-9]\d{0,6}" + ("" if one else r"(:[A-Z]{1,3}[1-9]\d{0,6})?"), ref):
        raise BridgeError("Give one cell, like B2." if one else "Give cells like B2 or A1:C10.")
    return ref


def _formula(f: str) -> str:
    """Only ordinary functions on cells of this workbook."""
    sheets: list[str] = []

    def quoted(m: re.Match) -> str:
        if m[0][0] == '"':
            return " 0 "                                       # a piece of text: harmless whatever it says
        sheets.append(m[0][1:-1])
        return "Sheet"
    bare = re.sub(r"""\"(?:[^"]|"")*"|'(?:[^']|'')*'""", quoted, f)
    if "'" in bare or '"' in bare:
        raise BridgeError("A quote in the formula isn't closed.")
    bad = [n for n in re.findall(r"([^\W\d][\w.]*)\s*\(", bare) if n.upper() not in _FUNCTIONS]
    if bad:
        raise BridgeError(f"The function {bad[0]} isn't one this can use.")
    if re.search(r"[|\[\]\\{}@#\x00-\x1f]", bare) or re.search(r"\.\w+\s*!", bare) \
            or any(re.search(r"[/:|\[\]\\]|\.\w{2,5}$", s) for s in sheets):
        raise BridgeError("Formulas can only use cells of this workbook, written like A1 or Sheet2!A1.")
    return f


@bridge.tool(0)
def workbooks() -> str:
    """The open workbooks with their sheets, and which one is in front."""
    return bridge.osa('''if (count of workbooks) is 0 then return ""
set out to "In front: " & name of active workbook & ", sheet " & name of active sheet of active workbook & linefeed
repeat with i from 1 to count of workbooks
set b to workbook i
set out to out & "- " & name of b & ":"
repeat with k from 1 to count of sheets of b
set out to out & " [" & name of sheet k of b & "]"
end repeat
if not (saved of b) then set out to out & " unsaved changes"
set out to out & linefeed
end repeat
return out''') or "No workbook is open."


@bridge.tool(0)
def read_range(cells: str = "", sheet: str = "", formulas: bool = False) -> str:
    """Read cells, like A1:C10, of the workbook in front. Without cells: everything filled in, up to 60 rows and 20 columns.
    formulas=true shows the formulas instead of the results."""
    raw = bridge.osa('''if (count of workbooks) is 0 then error "No workbook is open."
if item 2 of argv is "" then
set ws to active sheet of active workbook
else
set ws to sheet (item 2 of argv) of active workbook
end if
if item 1 of argv is "" then
set r to used range of ws
else
set r to range (item 1 of argv) of ws
end if
set cellEnd to item 6 of argv
set nr to count of rows of r
set nc to count of columns of r
set res to (name of ws) & cellEnd & (first row index of r) & cellEnd & (first column index of r) & cellEnd & nr & cellEnd & nc & item 8 of argv
set mr to (item 3 of argv) as integer
set mc to (item 4 of argv) as integer
if nr < mr then set mr to nr
if nc < mc then set mc to nc
set r to get resize r row size mr column size mc
if item 5 of argv is "yes" then
set v to formula of r
else
set v to string value of r
if class of v is not list and (mr > 1 or mc > 1) then set v to value of r
end if
if class of v is not list then set v to {v}
if class of item 1 of v is not list then set v to {v}
repeat with i from 1 to count of v
set oneRow to item i of v
repeat with k from 1 to count of oneRow
set c to item k of oneRow
if c is missing value then set c to ""
set res to res & (c as text) & cellEnd
end repeat
set res to res & item 7 of argv
end repeat
return res''', _ref(cells) if str(cells).strip() else "", str(sheet).strip(), ROWS, COLS, "yes" if formulas else "no", CELL, ROW, HEAD, timeout=60)
    head, _, body = raw.partition(HEAD)
    h = head.split(CELL)
    if len(h) != 5:
        return "Excel gave no cells back."
    name, top, left, rows, cols = h[0], *(int(float(x)) for x in h[1:])
    lines = [f"Sheet {name}, columns {_letters(left)} to {_letters(left + min(cols, COLS) - 1)}:"]
    for i, row in enumerate(body.split(ROW)[:-1]):
        got = [re.sub(r"\s+", " ", c).strip() for c in row.split(CELL)[:-1]]
        if any(got):
            lines.append(f"{top + i}: " + " | ".join(got))
    if len(lines) == 1:
        lines.append("All empty.")
    if rows > ROWS or cols > COLS:
        lines.append(f"(There are {rows} rows and {cols} columns; ask for a smaller range to see the rest.)")
    return "\n".join(lines)


@bridge.tool(2)
def put_cell(cell: str, value: str, sheet: str = "") -> str:
    """Put a value, or a formula that starts with =, in one cell of the workbook in front. It isn't saved."""
    ref, v = _ref(cell, one=True), str(value).strip()
    if len(v) > 4000:
        raise BridgeError("That's too long for one cell.")
    is_formula = v.startswith("=")
    if is_formula:
        v = _formula(v)
    elif v[:1] in tuple("+-@＝＋－＠") and not re.fullmatch(r"[+-]?[$€£]?[\d.,]+%?", v):
        v = "'" + v                          # Excel would read it as a formula; the ' keeps it text
    out = bridge.osa('''if (count of workbooks) is 0 then error "No workbook is open."
if item 3 of argv is "" then
set ws to active sheet of active workbook
else
set ws to sheet (item 3 of argv) of active workbook
end if
set c to range (item 1 of argv) of ws
set old to (formula of c) as text
if item 4 of argv is "yes" then
set formula of c to item 2 of argv
else
set value of c to item 2 of argv
end if
return (name of ws) & item 5 of argv & old & item 5 of argv & ((string value of c) as text)''',
                     ref, v, str(sheet).strip(), "yes" if is_formula else "no", CELL).split(CELL)
    if len(out) != 3:
        raise BridgeError("Excel didn't confirm the change.")
    return f"{ref} on sheet {out[0]} now shows {out[2] or 'nothing'}. Before: {out[1] or 'empty'}. Not saved yet."


@bridge.tool(1)
def open_file(path: str) -> str:
    """Open a workbook (.xlsx, .xls or .csv) in Excel."""
    p = in_path(path, ".xlsx", ".xls", ".csv")                 # not .xlsm: those carry macros
    run(["/usr/bin/open", "-b", bridge.bundle, p], timeout=30)
    seen = bridge.osa('''repeat 32 times
repeat with i from 1 to count of workbooks
if name of workbook i is item 1 of argv then return "yes"
end repeat
delay 0.25
end repeat
return "no"''', p.name, launch=True)
    return f"{p.name} is open." if seen == "yes" else f"Asked Excel to open {p.name}, but it isn't in the list of open workbooks yet."


@bridge.tool(1)
def save_copy(name: str) -> str:
    """Copy the workbook in front to a new file in the workspace. It must have been saved first."""
    out = bridge.osa('''if (count of workbooks) is 0 then error "No workbook is open."
set b to active workbook
if not (saved of b) then error name of b & " has unsaved changes. Save it in Excel first."
if path of b is "" then error name of b & " was never saved. Save it in Excel first."
return full name of b''')
    if not out:
        raise BridgeError("Excel didn't say where the workbook is.")
    if "://" in out:
        raise BridgeError("This workbook is in the cloud, not on this Mac, so it can't be copied from here.")
    if not out.startswith("/"):                                # the old way of writing paths, Macintosh HD:Users:…
        out = "/Volumes/" + out.replace("/", "\0").replace(":", "/").replace("\0", ":")
    src = in_path(out)
    p = out_path(name, src.suffix.lower())
    shutil.copyfile(src, p)
    return made(p)


def setup(ws) -> None:
    (ws / "marks.xlsx").write_bytes(b"PK")


SAMPLES = {"workbooks": {}, "read_range": {"cells": "A1:C10"}, "put_cell": {"cell": "B2", "value": "=SUM(A1:A9)"},
           "open_file": {"path": "marks.xlsx"}, "save_copy": {"name": "marks copy"}}
