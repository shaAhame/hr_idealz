# iDealz Payslip Generator — Vercel Deployment Guide to HR

## Project Structure

```
idealz-payslip/
├── vercel.json          ← routing config
├── requirements.txt     ← Python packages (auto-installed by Vercel)
├── api/
│   ├── employees.py     ← POST /api/employees  (reads payroll, returns employees + warnings)
│   └── generate.py      ← POST /api/generate   (generates all PDFs → ZIP download)
└── public/
    └── index.html       ← the web app UI
```

---

## Deploy to Vercel (One Time Setup)

### Step 1 — Create a GitHub repo
1. Go to [github.com](https://github.com) → **New repository**
2. Name it `idealz-payslip`
3. Upload all files from this folder into the repo (keep the folder structure exactly)

### Step 2 — Deploy to Vercel
1. Go to [vercel.com](https://vercel.com) and sign up (free)
2. Click **"Add New Project"**
3. Import your GitHub repo `idealz-payslip`
4. Vercel auto-detects the Python functions — click **Deploy**
5. Done! Your app is live at `https://idealz-payslip.vercel.app`

### Step 3 — Share with HR
- Send the URL to your KHR team
- No installation needed — works in any browser, on any device
- Upload Excel → click Generate → ZIP downloads automatically

---

## How HR Uses It Every Month

1. Open the URL in any browser
2. Upload the month's payroll Excel (e.g. `NOV-PAY-IDEALZ-26.xlsx`)
3. The pay period is filled in automatically from the sheet title (`Payroll - November 2026` → `NOV 2026`); change it if needed
4. Check the yellow **"Please check these rows"** box, if it appears (see below)
5. Click **Generate & Download All PDFs**
6. Extract the ZIP — one PDF per employee — ready to send

---

## Payroll Excel Format

Sheet named `Payroll` (or the first sheet). Title in row 1, group headers in row 4,
**column headers in row 5**, employees from row 6, totals row at the bottom (ignored).

| Col | Header | Shown on payslip as |
|---|---|---|
| A | EPF No | EPF No |
| B | Employee Name | Name |
| C | Department | Department |
| D | Designation | Designation |
| E | EPF Member (E/N) | EPF Member: Yes / No |
| F | Basic Salary | Earnings |
| G | BRA 2 (Act 2016) | Earnings |
| H | BRA 1 (Act 2005) | Earnings |
| I | Salary for EPF (Basic + BRA 1 + BRA 2) | Earnings (sub-total) |
| J | Fixed Allowance (Non-EPF) | Earnings |
| K | Gross Earnings | Earnings (sub-total) |
| L | Accessories Commission | Earnings |
| M | Daily Commission | Earnings |
| N | Pre-owned Commission | Earnings |
| O | Additional Working Days (No.) | Attendance + label "(n days)" |
| P | Additional Working Days (Rs.) | Earnings |
| Q | MRP Incentive | Earnings |
| R | Total Income | **TOTAL INCOME** |
| S | Working Days | Attendance |
| T | No-Pay Leave Days | Attendance + label "(n days)" |
| U | No-Pay Deduction | Deductions |
| V | Late Attendance | Deductions |
| W | EPF Employee 8% | Deductions |
| X | Daily Commission Advance | Deductions |
| Y | Pre-owned Commission Advance | Deductions |
| Z | MRP Incentive Released | Deductions |
| AA | Salary Advance | Deductions |
| AB | Loan Deductions | Deductions |
| AC | Total Deductions | **TOTAL DEDUCTIONS** |
| AD | Net Salary Payable | **NET SALARY PAYABLE** |
| AE | EPF Employer 12% | Employer contributions |
| AF | ETF Employer 3% | Employer contributions |
| AG | Total Cost to Company | *(not printed on payslip)* |

* Columns are found by **header text**, so moving or inserting columns is fine as long as the header names stay the same.
* Every amount on the payslip is taken **exactly** from the sheet — including Total Income, Total Deductions and Net Salary. Nothing is recalculated.
* If a file was saved by a tool that does not store calculated values, the formulas are calculated by the generator.

### "Please check these rows" warnings

The generator cross-checks each row and lists anything that doesn't add up
(payslips are still generated with the sheet's figures). It flags:

* Gross Earnings ≠ Basic + BRA 2 + BRA 1 + Fixed Allowance
* Total Income ≠ Gross + commissions + additional days + MRP incentive
* Total Deductions ≠ sum of deduction columns
* Net Salary ≠ Total Income − Total Deductions, or negative
* EPF Member = N but EPF 8% deducted, or EPF Member = E but no EPF 8%
* Excel errors such as `#DIV/0!` (e.g. Working Days left at 0)

The same list is saved in the ZIP as `_CHECK_THESE_ROWS.txt`.

---

## Vercel Free Plan Limits

| Limit | Free Tier | Your Usage |
|---|---|---|
| Serverless function timeout | 10 seconds | ~3-4 sec for 30 employees ✓ |
| Bandwidth | 100 GB/month | ~1 MB per run ✓ |
| Deployments | Unlimited | ✓ |
| Custom domain | Yes | Optional |

---

## Custom Domain (Optional)

In Vercel dashboard → **Settings → Domains** → add `payslip.idealz.lk`
Requires a DNS CNAME record at your domain registrar.

---

*iDealz Lanka (Pvt) Ltd — HR Systems*
