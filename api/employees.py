from http.server import BaseHTTPRequestHandler
import json

# ═══════════════════════════════════════════════════════════════════════════
#  PAYROLL LOADER  — shared by api/employees.py and api/generate.py
#  (Vercel bundles each function separately, so this block is duplicated in
#   both files. If you change it, change it in BOTH files.)
# ═══════════════════════════════════════════════════════════════════════════
#
#  Expected sheet layout (NOV-PAY-IDEALZ format):
#    Row 1      : title, e.g. "Payroll - November 2026"  (used to detect period)
#    Row 4      : group headers (Employee Details / Basic Pay / ...)
#    Row 5      : column headers  ← detected automatically
#    Row 6 ...  : one row per employee
#    Last row   : column totals (no employee name → ignored)
#
#    A  EPF No                         R  Total Income
#    B  Employee Name                  S  Working Days
#    C  Department                     T  No-Pay Leave Days
#    D  Designation                    U  No-Pay Deduction
#    E  EPF Member (E/N)               V  Late Attendance
#    F  Basic Salary                   W  EPF Employee 8%
#    G  BRA 2 (Act 2016)               X  Daily Commission Advance
#    H  BRA 1 (Act 2005)               Y  Pre-owned Commission Advance
#    I  Salary for EPF                 Z  MRP Incentive Released
#    J  Fixed Allowance (Non-EPF)      AA Salary Advance
#    K  Gross Earnings                 AB Loan Deductions
#    L  Accessories Commission         AC Total Deductions
#    M  Daily Commission               AD Net Salary Payable
#    N  Pre-owned Commission           AE EPF Employer 12%
#    O  Additional Working Days (No.)  AF ETF Employer 3%
#    P  Additional Working Days (Rs.)  AG Total Cost to Company
#    Q  MRP Incentive
#
#  Columns are matched by HEADER TEXT, not by position, so inserting or
#  re-ordering columns in the sheet will not break the generator.

import io, math, re
import openpyxl
from openpyxl.utils import column_index_from_string, get_column_letter

FIELDS = [
    # key                       header aliases (compared after normalising)
    ('epf_no',                  ['EPF No', 'EPF Number', 'EPF NO.']),
    ('name',                    ['Employee Name', 'Name']),
    ('department',              ['Department']),
    ('designation',             ['Designation']),
    ('epf_member',              ['EPF Member (E/N)', 'EPF Member']),
    ('basic_salary',            ['Basic Salary']),
    ('bra2',                    ['BRA 2 (Act 2016)', 'BRA 2']),
    ('bra1',                    ['BRA 1 (Act 2005)', 'BRA 1']),
    ('salary_for_epf',          ['Salary for EPF (Basic + BRA 1 + BRA 2)', 'Salary for EPF']),
    ('fixed_allowance',         ['Fixed Allowance (Non-EPF)', 'Fixed Allowance']),
    ('gross_earnings',          ['Gross Earnings']),
    ('accessories_commission',  ['Accessories Commission']),
    ('daily_commission',        ['Daily Commission']),
    ('pre_owned_commission',    ['Pre-owned Commission', 'Pre Owned Commission']),
    ('add_days_no',             ['Additional Working Days (No.)', 'Additional Working Days (No)']),
    ('add_days_rs',             ['Additional Working Days (Rs.)', 'Additional Working Days (Rs)']),
    ('mrp_incentive',           ['MRP Incentive']),
    ('total_income',            ['Total Income']),
    ('working_days',            ['Working Days']),
    ('no_pay_days',             ['No-Pay Leave Days', 'No Pay Leave Days']),
    ('no_pay_deduction',        ['No-Pay Deduction', 'No Pay Deduction']),
    ('late_attendance',         ['Late Attendance']),
    ('epf_employee_8',          ['EPF Employee 8%']),
    ('daily_comm_advance',      ['Daily Commission Advance']),
    ('pre_owned_comm_advance',  ['Pre-owned Commission Advance', 'Pre Owned Commission Advance']),
    ('mrp_released',            ['MRP Incentive Released']),
    ('salary_advance',          ['Salary Advance']),
    ('loan_deductions',         ['Loan Deductions', 'Loan Deduction']),
    ('total_deductions',        ['Total Deductions']),
    ('net_salary',              ['Net Salary Payable', 'Net Salary']),
    ('epf_employer_12',         ['EPF Employer 12%']),
    ('etf_employer_3',          ['ETF Employer 3%']),
    ('total_cost',              ['Total Cost to Company']),
]
TEXT_FIELDS = {'epf_no', 'name', 'department', 'designation', 'epf_member'}
REQUIRED    = {'name', 'total_income', 'total_deductions', 'net_salary'}

MONTHS = ['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN',
          'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC']
FULL_MONTHS = ['JANUARY', 'FEBRUARY', 'MARCH', 'APRIL', 'MAY', 'JUNE', 'JULY',
               'AUGUST', 'SEPTEMBER', 'OCTOBER', 'NOVEMBER', 'DECEMBER']


def _norm(s):
    """'MRP  Incentive' / 'mrp incentive' → 'mrpincentive'."""
    return re.sub(r'[^a-z0-9%]', '', str(s or '').lower())


_ALIAS = {}
for _k, _names in FIELDS:
    for _n in _names:
        _ALIAS[_norm(_n)] = _k


def safe(val, default=0.0):
    """Cell value → float. Blank, text, NaN and Excel errors (#DIV/0!) → 0."""
    if val is None or isinstance(val, bool):
        return default
    if isinstance(val, (int, float)):
        return default if (isinstance(val, float) and (math.isnan(val) or math.isinf(val))) else float(val)
    s = str(val).strip().replace(',', '')
    if s.upper().startswith('LKR'):
        s = s[3:].strip()
    if s.startswith('(') and s.endswith(')'):  # accounting negative (1,000)
        s = '-' + s[1:-1]
    try:
        return float(s)
    except ValueError:
        return default


def safe_str(val, default=''):
    if val is None:
        return default
    if isinstance(val, float):
        if math.isnan(val):
            return default
        if val.is_integer():
            return str(int(val))
    return str(val).strip()


def _is_error(v):
    return isinstance(v, str) and v.strip().startswith('#') and v.strip().upper() in (
        '#DIV/0!', '#VALUE!', '#REF!', '#NAME?', '#N/A', '#NUM!', '#NULL!')


# ── Mini formula evaluator ─────────────────────────────────────────────────
#  Only used when a formula cell has NO saved value (file produced by a tool
#  that does not calculate). Files saved by Excel / Google Sheets / LibreOffice
#  already contain the calculated values and those are used as-is.

_TOKEN = re.compile(r"""\s*(?:
      (?P<range>\$?[A-Z]{1,3}\$?\d+:\$?[A-Z]{1,3}\$?\d+)
    | (?P<cell>\$?[A-Z]{1,3}\$?\d+)
    | (?P<func>[A-Z][A-Z0-9.]*)\s*\(
    | (?P<num>\d+(?:\.\d*)?|\.\d+)
    | (?P<op><>|<=|>=|[-+*/^%(),=<>])
)""", re.X)


class FormulaError(Exception):
    pass


class _Evaluator:
    def __init__(self, ws_formula, ws_values):
        self.f, self.v = ws_formula, ws_values
        self.memo, self.stack = {}, set()

    def cell(self, ref):
        ref = ref.replace('$', '')
        if ref in self.memo:
            return self.memo[ref]
        if ref in self.stack:
            raise FormulaError(f'circular reference at {ref}')
        cached = self.v[ref].value
        formula = self.f[ref].value
        if isinstance(formula, str) and formula.startswith('=') and cached is None:
            self.stack.add(ref)
            try:
                val = self.evaluate(formula[1:], ref)
            finally:
                self.stack.discard(ref)
        else:
            val = cached
        self.memo[ref] = val
        return val

    def num(self, ref):
        return safe(self.cell(ref))

    def range_vals(self, rng):
        a, b = rng.replace('$', '').split(':')
        ma, mb = re.match(r'([A-Z]+)(\d+)', a), re.match(r'([A-Z]+)(\d+)', b)
        c1, c2 = sorted((column_index_from_string(ma[1]), column_index_from_string(mb[1])))
        r1, r2 = sorted((int(ma[2]), int(mb[2])))
        return [self.num(f'{get_column_letter(c)}{r}')
                for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)]

    def evaluate(self, text, where):
        toks, pos, s = [], 0, text.upper()
        while pos < len(s):
            if s[pos:].strip() == '':
                break
            m = _TOKEN.match(s, pos)
            if not m:
                raise FormulaError(f'cannot read formula ={text} in {where}')
            kind = m.lastgroup
            toks.append((kind, m.group(kind)))
            pos = m.end()
        saved = getattr(self, 'toks', None), getattr(self, 'i', 0), getattr(self, 'where', '')
        self.toks, self.i, self.where = toks, 0, where
        try:
            val = self._expr()
            if self.i != len(self.toks):
                raise FormulaError(f'cannot read formula ={text} in {where}')
            return val
        finally:
            self.toks, self.i, self.where = saved

    # grammar: expr := term (('+'|'-') term)* ; term := power (('*'|'/') power)*
    #          power := unary ('^' unary)* ; unary := ('-'|'+') unary | postfix
    #          postfix := atom '%'*
    def _peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def _take(self):
        t = self._peek(); self.i += 1; return t

    def _expr(self):
        v = self._term()
        while self._peek() in (('op', '+'), ('op', '-')):
            op = self._take()[1]
            r = self._term()
            v = v + r if op == '+' else v - r
        return v

    def _term(self):
        v = self._power()
        while self._peek() in (('op', '*'), ('op', '/')):
            op = self._take()[1]
            r = self._power()
            if op == '*':
                v = v * r
            else:
                if r == 0:
                    raise FormulaError(f'division by zero in {self.where}')
                v = v / r
        return v

    def _power(self):
        v = self._unary()
        while self._peek() == ('op', '^'):
            self._take(); v = v ** self._unary()
        return v

    def _unary(self):
        if self._peek() == ('op', '-'):
            self._take(); return -self._unary()
        if self._peek() == ('op', '+'):
            self._take(); return self._unary()
        v = self._atom()
        while self._peek() == ('op', '%'):
            self._take(); v = v / 100.0
        return v

    def _args(self):
        args = []
        if self._peek() == ('op', ')'):
            self._take(); return args
        while True:
            if self._peek()[0] == 'range':
                args.append(self.range_vals(self._take()[1]))
            else:
                args.append([self._expr()])
            t = self._take()
            if t == ('op', ')'):
                return args
            if t != ('op', ','):
                raise FormulaError(f'bad function arguments in {self.where}')

    def _atom(self):
        kind, val = self._take()
        if kind == 'num':
            return float(val)
        if kind == 'cell':
            return self.num(val)
        if kind == 'op' and val == '(':
            v = self._expr()
            if self._take() != ('op', ')'):
                raise FormulaError(f'missing ) in {self.where}')
            return v
        if kind == 'func':
            args = self._args()
            flat = [x for a in args for x in a]
            if val == 'SUM':   return sum(flat)
            if val == 'MIN':   return min(flat) if flat else 0.0
            if val == 'MAX':   return max(flat) if flat else 0.0
            if val == 'ABS':   return abs(flat[0])
            if val == 'ROUND':
                d = int(flat[1]) if len(flat) > 1 else 0
                q = 10 ** d
                x = flat[0] * q
                return (math.floor(x + 0.5) if x >= 0 else -math.floor(-x + 0.5)) / q
            raise FormulaError(f'function {val}() in {self.where} is not supported')
        raise FormulaError(f'unexpected "{val}" in formula at {self.where}')


# ── Workbook reading ───────────────────────────────────────────────────────

def _find_header(ws, max_scan=20):
    """Return (row_number, {field_key: column_index}) for the header row."""
    for r in range(1, min(ws.max_row, max_scan) + 1):
        cols = {}
        for c in range(1, ws.max_column + 1):
            key = _ALIAS.get(_norm(ws.cell(r, c).value))
            if key and key not in cols:
                cols[key] = c
        if 'name' in cols and len(cols) >= 5:
            return r, cols
    return None, None


def _detect_period(ws, header_row):
    """'Payroll - November 2026' → 'NOV 2026'. Returns '' if not found."""
    for r in range(1, header_row):
        for c in range(1, min(ws.max_column, 10) + 1):
            v = ws.cell(r, c).value
            if not isinstance(v, str):
                continue
            up = v.upper()
            yr = re.search(r'(20\d\d)', up)
            for i, full in enumerate(FULL_MONTHS):
                if re.search(r'\b(' + full + r'|' + MONTHS[i] + r')\b', up):
                    return f'{MONTHS[i]} {yr.group(1)}' if yr else MONTHS[i]
    return ''


def load_payroll(file_bytes):
    """
    Read the payroll workbook.
    Returns (employees, period, warnings)
      employees : list of dicts keyed by FIELDS keys (+ '_row')
      period    : pay period detected from the title row, e.g. 'NOV 2026'
      warnings  : list of human-readable strings (sheet inconsistencies)
    """
    try:
        wb_v = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
        wb_f = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=False)
    except Exception:
        raise ValueError('Could not open the file. Please upload the payroll as an .xlsx file '
                         '(in Excel: File → Save As → Excel Workbook).')

    # Prefer a sheet called "Payroll", otherwise the first sheet that has the headers
    names = wb_v.sheetnames
    order = sorted(names, key=lambda n: 0 if n.strip().lower() == 'payroll' else 1)
    ws_v = ws_f = None
    for n in order:
        hr, cols = _find_header(wb_v[n])
        if hr:
            ws_v, ws_f, header_row = wb_v[n], wb_f[n], hr
            break
    if ws_v is None:
        raise ValueError('Could not find the header row (a row containing "Employee Name") '
                         'in the uploaded file.')

    missing = sorted(REQUIRED - set(cols))
    if missing:
        label = {k: v[0] for k, v in FIELDS}
        raise ValueError('Missing required column(s): ' + ', '.join(label[m] for m in missing))

    period = _detect_period(ws_v, header_row)
    ev = _Evaluator(ws_f, ws_v)
    warnings, employees = [], []

    for r in range(header_row + 1, ws_v.max_row + 1):
        raw_name = ws_v.cell(r, cols['name']).value
        name = safe_str(raw_name)
        if not name or not isinstance(raw_name, str) or len(name) < 2:
            continue      # blank rows, the totals row, etc.

        emp = {'_row': r}
        for key, _ in FIELDS:
            c = cols.get(key)
            if c is None:
                emp[key] = '' if key in TEXT_FIELDS else 0.0
                continue
            ref = f'{get_column_letter(c)}{r}'
            try:
                val = ev.cell(ref)
            except FormulaError as e:
                if 'division by zero' in str(e):
                    val = 0.0
                    warnings.append(f'{name} (row {r}): {ref} divides by zero — shown as 0.')
                else:
                    raise ValueError(f'Row {r} ({name}): {e}. Open the file in Excel, '
                                     f'save it, and upload again.')
            if _is_error(val):
                warnings.append(f'{name} (row {r}): cell {ref} shows {val} — shown as 0.')
                val = 0.0
            emp[key] = safe_str(val) if key in TEXT_FIELDS else safe(val)
        employees.append(emp)
        warnings.extend(_check(emp, cols))

    if not employees:
        raise ValueError('No employee rows found below the header row.')
    return employees, period, warnings


def _check(e, cols):
    """Cross-check the sheet's own totals so HR can spot formula mistakes."""
    w, n = [], f"{e['name']} (row {e['_row']})"

    def off(a, b):
        return abs(a - b) > 0.01

    def has(*keys):
        return all(k in cols for k in keys)

    if has('basic_salary', 'bra2', 'bra1', 'fixed_allowance', 'gross_earnings'):
        exp = e['basic_salary'] + e['bra2'] + e['bra1'] + e['fixed_allowance']
        if off(e['gross_earnings'], exp):
            w.append(f"{n}: Gross Earnings is {e['gross_earnings']:,.2f} but "
                     f"Basic + BRA 2 + BRA 1 + Fixed Allowance = {exp:,.2f}.")
    inc = ['gross_earnings', 'accessories_commission', 'daily_commission',
           'pre_owned_commission', 'add_days_rs', 'mrp_incentive']
    if has(*inc):
        exp = sum(e[k] for k in inc)
        if off(e['total_income'], exp):
            w.append(f"{n}: Total Income is {e['total_income']:,.2f} but its parts add up to {exp:,.2f}.")
    ded = ['no_pay_deduction', 'late_attendance', 'epf_employee_8', 'daily_comm_advance',
           'pre_owned_comm_advance', 'mrp_released', 'salary_advance', 'loan_deductions']
    if has(*ded):
        exp = sum(e[k] for k in ded)
        if off(e['total_deductions'], exp):
            w.append(f"{n}: Total Deductions is {e['total_deductions']:,.2f} but its parts add up to {exp:,.2f}.")
    if off(e['net_salary'], e['total_income'] - e['total_deductions']):
        w.append(f"{n}: Net Salary is {e['net_salary']:,.2f} but Total Income − Total Deductions = "
                 f"{e['total_income'] - e['total_deductions']:,.2f}.")
    if e['net_salary'] < 0:
        w.append(f"{n}: Net Salary is negative ({e['net_salary']:,.2f}).")
    if e.get('epf_member', '').upper().startswith('N') and e.get('epf_employee_8', 0) > 0:
        w.append(f"{n}: marked EPF Member = N but EPF 8% of {e['epf_employee_8']:,.2f} is deducted.")
    if (e.get('epf_member', '').upper().startswith('E') and 'epf_employee_8' in cols
            and e.get('salary_for_epf', 0) > 0 and abs(e.get('epf_employee_8', 0)) < 0.005):
        w.append(f"{n}: marked EPF Member = E but no EPF 8% is deducted.")
    return w

# ═══════════════════════════ END PAYROLL LOADER ════════════════════════════


# ── HTTP helpers ─────────────────────────────────────────────────────────────

def parse_multipart(content_type, body_bytes):
    boundary = None
    for part in content_type.split(';'):
        p = part.strip()
        if p.startswith('boundary='):
            boundary = p[9:].strip('"').strip(); break
    if not boundary:
        return {}, {}
    fields, files = {}, {}
    sep = ('--' + boundary).encode()
    for chunk in body_bytes.split(sep)[1:]:
        if chunk.strip() in (b'--', b'--\r\n', b''): continue
        if b'\r\n\r\n' not in chunk: continue
        hdr_raw, value = chunk.split(b'\r\n\r\n', 1)
        if value.endswith(b'\r\n'):
            value = value[:-2]          # strip only the multipart CRLF, never file bytes
        name = filename = None
        for line in hdr_raw.decode('utf-8', errors='replace').split('\r\n'):
            if 'Content-Disposition' in line:
                for item in line.split(';'):
                    item = item.strip()
                    if item.startswith('name='): name = item[5:].strip('"')
                    elif item.startswith('filename='): filename = item[9:].strip('"')
        if name:
            if filename is not None: files[name] = value
            else: fields[name] = value.decode('utf-8', errors='replace')
    return fields, files


def summarize(file_bytes):
    employees, period, warnings = load_payroll(file_bytes)
    depts = sorted({e['department'] for e in employees if e['department']})
    return {
        'count':       len(employees),
        'period':      period,
        'names':       [e['name'] for e in employees],
        'employees':   [{'name': e['name'],
                         'epf_no': e['epf_no'],
                         'department': e['department'],
                         'designation': e['designation'],
                         'net_salary': round(e['net_salary'], 2)} for e in employees],
        'departments': depts,
        'total_net':   round(sum(e['net_salary'] for e in employees), 2),
        'warnings':    warnings,
    }


# ── Vercel handler ───────────────────────────────────────────────────────────

class handler(BaseHTTPRequestHandler):

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors(); self.end_headers()

    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        body   = self.rfile.read(length)
        ct     = self.headers.get('Content-Type', '')
        _, files = parse_multipart(ct, body)

        try:
            file_bytes = files.get('payroll')
            if not file_bytes:
                return self._json(400, {'error': 'No payroll file uploaded'})
            self._json(200, summarize(file_bytes))
        except ValueError as e:
            self._json(400, {'error': str(e)})
        except Exception as e:
            self._json(500, {'error': f'Unexpected error: {e}'})

    def _json(self, status, obj):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self._cors()
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')

    def log_message(self, *args): pass
