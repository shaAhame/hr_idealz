from http.server import BaseHTTPRequestHandler
import json, zipfile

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


# ── PDF generation ───────────────────────────────────────────────────────────

from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas


def lkr(val):
    return '-' if abs(val) < 0.005 else f"LKR {val:,.2f}"


def days(val):
    """2.0 → '2', 1.5 → '1.5'."""
    return f'{val:g}'


def days_lbl(val):
    """(1 day) / (2 days) / (1.5 days)."""
    return f" ({days(val)} day)" if val == 1 else f" ({days(val)} days)"


def draw_payslip_pdf(emp, pay_period):
    buf = io.BytesIO()
    W, H = A4
    c = canvas.Canvas(buf, pagesize=A4)
    c.setTitle(f"Payslip - {emp['name']} - {pay_period}")
    c.setAuthor('iDealz Lanka (Pvt) Ltd')

    DARK   = colors.HexColor('#1a1a2e')
    ACCENT = colors.HexColor('#0f4c75')
    LIGHT  = colors.HexColor('#f0f4f8')
    MID    = colors.HexColor('#dbe4ee')
    GREEN  = colors.HexColor('#1b7a4e')
    RED    = colors.HexColor('#c0392b')
    WHITE  = colors.white
    GRAY   = colors.HexColor('#6b7280')
    SKY    = colors.HexColor('#7ec8e3')

    m  = 18 * mm
    cw = W - 2 * m

    # ── Header ───────────────────────────────────────────────────────────────
    c.setFillColor(DARK);   c.rect(0, H-38*mm, W, 38*mm, fill=1, stroke=0)
    c.setFillColor(ACCENT); c.rect(0, H-42*mm, W,  5*mm, fill=1, stroke=0)
    c.setFont('Helvetica-Bold', 16); c.setFillColor(WHITE)
    c.drawString(m, H-15*mm, 'iDealz Lanka (Pvt) Ltd')
    c.setFont('Helvetica', 9); c.setFillColor(colors.HexColor('#a0b4c8'))
    c.drawString(m, H-22*mm, 'No. 86, Galle Road, Colombo 04   |   0777 243 243   |   hr@idealz.lk')
    c.setFont('Helvetica-Bold', 11); c.setFillColor(SKY)
    c.drawRightString(W-m, H-15*mm, 'SALARY PAYSLIP')
    c.setFont('Helvetica', 9); c.setFillColor(colors.HexColor('#a0b4c8'))
    c.drawRightString(W-m, H-22*mm, pay_period.upper())

    # ── Employee card ────────────────────────────────────────────────────────
    epf_no = emp['epf_no'] if emp['epf_no'] not in ('', '0') else '-'
    member = emp['epf_member'].strip().upper()
    member_txt = 'Yes' if member.startswith('E') or member.startswith('Y') else \
                 'No' if member.startswith('N') else '-'

    iy = H - 50*mm
    card_h = 27*mm
    c.setFillColor(LIGHT); c.roundRect(m, iy-card_h, cw, card_h, 3*mm, fill=1, stroke=0)
    c.setFont('Helvetica-Bold', 12); c.setFillColor(DARK)
    c.drawString(m+5*mm, iy-7*mm, (emp['name'] or 'N/A').upper())
    c.setFont('Helvetica', 8); c.setFillColor(GRAY)
    c.drawString(m+5*mm, iy-12.5*mm, (emp['designation'] or '-').upper())
    c.drawString(m+5*mm, iy-17.5*mm, (emp['department'] or '-').upper())

    c.setFont('Helvetica-Bold', 8); c.setFillColor(ACCENT)
    c.drawRightString(W-m-5*mm, iy-7*mm, f'EPF No: {epf_no}')
    c.setFont('Helvetica', 8); c.setFillColor(GRAY)
    c.drawRightString(W-m-5*mm, iy-12.5*mm, f'EPF Member: {member_txt}')
    c.drawRightString(W-m-5*mm, iy-17.5*mm, f'Pay Period: {pay_period.upper()}')

    # attendance strip
    c.setStrokeColor(MID); c.setLineWidth(0.5)
    c.line(m+5*mm, iy-20.5*mm, W-m-5*mm, iy-20.5*mm)
    c.setFont('Helvetica', 8); c.setFillColor(DARK)
    att = [
        ('Working Days', days(emp['working_days'])),
        ('No-Pay Leave Days', days(emp['no_pay_days'])),
        ('Additional Working Days', days(emp['add_days_no'])),
    ]
    seg = (cw - 10*mm) / len(att)
    for i, (lbl, val) in enumerate(att):
        x = m + 5*mm + i * seg
        c.setFillColor(GRAY); c.setFont('Helvetica', 8)
        c.drawString(x, iy-25*mm, f'{lbl}:')
        c.setFillColor(DARK); c.setFont('Helvetica-Bold', 8)
        c.drawString(x + c.stringWidth(f'{lbl}: ', 'Helvetica', 8), iy-25*mm, val)

    half = cw / 2 - 3*mm
    ty   = iy - card_h - 8*mm
    RH, HH = 7*mm, 8*mm

    def hdr(x, y, w, t):
        c.setFillColor(ACCENT); c.rect(x, y, w, HH, fill=1, stroke=0)
        c.setFont('Helvetica-Bold', 9); c.setFillColor(WHITE)
        c.drawString(x+4*mm, y+2.5*mm, t)
        c.drawRightString(x+w-4*mm, y+2.5*mm, 'AMOUNT (LKR)')

    def row(x, y, w, lbl, val, bold=False, alt=False, vc=None):
        if alt: c.setFillColor(LIGHT); c.rect(x, y, w, RH, fill=1, stroke=0)
        if not lbl: return            # blank padding row — background stripe only
        c.setFont('Helvetica-Bold' if bold else 'Helvetica', 8); c.setFillColor(DARK)
        c.drawString(x+4*mm, y+2.2*mm, lbl)
        c.setFillColor(vc or (DARK if bold else GREEN))
        c.drawRightString(x+w-4*mm, y+2.2*mm, lkr(val))

    def tot(x, y, w, lbl, val, vc=None):
        c.setFillColor(MID); c.rect(x, y, w, RH, fill=1, stroke=0)
        c.setFont('Helvetica-Bold', 9); c.setFillColor(DARK)
        c.drawString(x+4*mm, y+2.2*mm, lbl)
        c.setFillColor(vc or DARK); c.drawRightString(x+w-4*mm, y+2.2*mm, lkr(val))

    # ── EARNINGS (values exactly as in the sheet) ────────────────────────────
    add_lbl = 'Additional Working Days'
    if emp['add_days_no']:
        add_lbl += days_lbl(emp['add_days_no'])
    earnings = [
        ('Basic Salary',               emp['basic_salary'],           False),
        ('BRA 2 (Act 2016)',           emp['bra2'],                   False),
        ('BRA 1 (Act 2005)',           emp['bra1'],                   False),
        ('Salary for EPF',             emp['salary_for_epf'],         True),
        ('Fixed Allowance (Non-EPF)',  emp['fixed_allowance'],        False),
        ('Gross Earnings',             emp['gross_earnings'],         True),
        ('Accessories Commission',     emp['accessories_commission'], False),
        ('Daily Commission',           emp['daily_commission'],       False),
        ('Pre-owned Commission',       emp['pre_owned_commission'],   False),
        (add_lbl,                      emp['add_days_rs'],            False),
        ('MRP Incentive',              emp['mrp_incentive'],          False),
    ]

    # ── DEDUCTIONS (values exactly as in the sheet) ──────────────────────────
    np_lbl = 'No-Pay Deduction'
    if emp['no_pay_days']:
        np_lbl += days_lbl(emp['no_pay_days'])
    deductions = [
        (np_lbl,                         emp['no_pay_deduction'],       False),
        ('Late Attendance',              emp['late_attendance'],        False),
        ('EPF Employee 8%',              emp['epf_employee_8'],         True),
        ('Daily Commission Advance',     emp['daily_comm_advance'],     False),
        ('Pre-owned Commission Advance', emp['pre_owned_comm_advance'], False),
        ('MRP Incentive Released',       emp['mrp_released'],           False),
        ('Salary Advance',               emp['salary_advance'],         False),
        ('Loan Deductions',              emp['loan_deductions'],        False),
    ]
    rows = max(len(earnings), len(deductions))
    earnings   += [('', 0, False)] * (rows - len(earnings))
    deductions += [('', 0, False)] * (rows - len(deductions))

    hdr(m, ty, half, 'EARNINGS')
    r = ty - RH
    for i, (lbl, v, b) in enumerate(earnings):
        row(m, r, half, lbl, v, b, alt=bool(i % 2)); r -= RH
    tot(m, r, half, 'TOTAL INCOME', emp['total_income'], GREEN)

    dx = m + half + 6*mm
    hdr(dx, ty, half, 'DEDUCTIONS')
    r2 = ty - RH
    for i, (lbl, v, b) in enumerate(deductions):
        row(dx, r2, half, lbl, v, b, alt=bool(i % 2),
            vc=RED if v > 0.005 else GRAY); r2 -= RH
    tot(dx, r2, half, 'TOTAL DEDUCTIONS', emp['total_deductions'], RED)

    # ── NET SALARY PAYABLE ───────────────────────────────────────────────────
    low    = min(r, r2)
    bottom = low - 20*mm
    c.setStrokeColor(colors.HexColor('#dde4ed')); c.setLineWidth(0.5)
    c.line(m, low - 6*mm, m + cw, low - 6*mm)

    c.setFillColor(DARK); c.roundRect(m, bottom, cw, 14*mm, 3*mm, fill=1, stroke=0)
    c.setFont('Helvetica', 10); c.setFillColor(SKY)
    c.drawString(m+8*mm, bottom + 5.5*mm, 'NET SALARY PAYABLE')
    c.setFont('Helvetica-Bold', 16); c.setFillColor(WHITE)
    c.drawRightString(W-m-8*mm, bottom + 4.5*mm, f"LKR {emp['net_salary']:,.2f}")

    # ── EMPLOYER CONTRIBUTIONS ───────────────────────────────────────────────
    epf_er, etf_er = emp['epf_employer_12'], emp['etf_employer_3']
    c.setStrokeColor(colors.HexColor('#dde4ed')); c.setLineWidth(0.5)
    c.line(m, bottom - 6*mm, m + cw, bottom - 6*mm)

    ey2 = bottom - 24*mm
    c.setFillColor(LIGHT); c.roundRect(m, ey2, cw, 16*mm, 3*mm, fill=1, stroke=0)
    c.setFont('Helvetica-Bold', 8); c.setFillColor(ACCENT)
    c.drawString(m+5*mm, ey2+10*mm, 'EMPLOYER CONTRIBUTIONS  (not deducted from employee)')
    c.setFont('Helvetica', 8); c.setFillColor(DARK)
    if abs(epf_er) < 0.005 and abs(etf_er) < 0.005:
        c.drawString(m+5*mm, ey2+4*mm, 'EPF & ETF: Not applicable for this employee')
    else:
        c.drawString(m+5*mm, ey2+4*mm,
                     f'EPF Employer 12%: LKR {epf_er:,.2f}   |   ETF Employer 3%: LKR {etf_er:,.2f}')

    # ── Footer ───────────────────────────────────────────────────────────────
    c.setFillColor(ACCENT); c.rect(0, 0, W, 8*mm, fill=1, stroke=0)
    c.setFont('Helvetica', 7); c.setFillColor(WHITE)
    c.drawCentredString(W/2, 2.5*mm, 'This is a system generated payslip   |   iDealz Lanka (Pvt) Ltd')

    c.save(); buf.seek(0)
    return buf.read()


def _file_part(s):
    s = re.sub(r'[\\/:*?"<>|]+', '-', s.strip())
    return re.sub(r'\s+', '_', s)


def build_zip(file_bytes, period=''):
    employees, detected, warnings = load_payroll(file_bytes)
    period = (period or '').strip() or detected or 'PAYSLIP'
    zip_buf, used = io.BytesIO(), set()
    with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for emp in employees:
            fname = f"Payslip_{_file_part(emp['name'])}_{_file_part(period)}.pdf"
            if fname.lower() in used:     # two employees with the same name
                epf = emp['epf_no'] if emp['epf_no'] not in ('', '0') else f"row{emp['_row']}"
                fname = f"Payslip_{_file_part(emp['name'])}_{_file_part(epf)}_{_file_part(period)}.pdf"
            used.add(fname.lower())
            zf.writestr(fname, draw_payslip_pdf(emp, period))
        if warnings:
            zf.writestr('_CHECK_THESE_ROWS.txt',
                        'The payroll sheet has values that do not add up.\n'
                        'Payslips show the figures exactly as they are in the sheet.\n\n'
                        + '\n'.join('- ' + w for w in warnings) + '\n')
    zip_buf.seek(0)
    return zip_buf.read(), period, len(employees)


# ── Vercel handler ───────────────────────────────────────────────────────────

class handler(BaseHTTPRequestHandler):

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors(); self.end_headers()

    def do_POST(self):
        length = int(self.headers.get('Content-Length', 0))
        body   = self.rfile.read(length)
        ct     = self.headers.get('Content-Type', '')
        fields, files = parse_multipart(ct, body)

        try:
            file_bytes = files.get('payroll')
            if not file_bytes:
                return self._json(400, {'error': 'No payroll file uploaded'})

            data, period, count = build_zip(file_bytes, fields.get('period', ''))
            fname = f"iDealz_Payslips_{_file_part(period)}.zip"

            self.send_response(200)
            self._cors()
            self.send_header('Content-Type', 'application/zip')
            self.send_header('Content-Disposition', f'attachment; filename="{fname}"')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('X-Payslip-Count', str(count))
            self.end_headers()
            self.wfile.write(data)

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
        self.send_header('Access-Control-Expose-Headers', 'X-Payslip-Count, Content-Disposition')

    def log_message(self, *args): pass
