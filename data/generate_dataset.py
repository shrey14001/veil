"""Generate the synthetic sample dataset (no real people) with deliberately tricky cases.

Outputs (in data/):
  customers.xlsx / customers.csv   loan-collections book, 150 rows, multiple loans per customer
  complaints.docx                  free-text complaint log (bonus document path)
  ground_truth.json                every raw PII value planted, used by the leakage tests
  TRICKY_CASES.md                  what each tricky case tests

Run:  python data/generate_dataset.py
"""
from __future__ import annotations

import json
import random
import sys
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from veil.recognizers import verhoeff_check_digit  # noqa: E402

OUT = Path(__file__).resolve().parent
rnd = random.Random(42)

FIRST = ["Aarav", "Vivaan", "Aditya", "Vihaan", "Arjun", "Sai", "Reyansh", "Ayaan", "Krishna", "Ishaan", "Ananya",
         "Diya", "Saanvi", "Aadhya", "Kavya", "Meera", "Neha", "Pooja", "Sneha", "Divya", "Rahul", "Vikram",
         "Suresh", "Mahesh", "Ganesh", "Lakshmi", "Deepa", "Kavitha", "Harish", "Naveen", "Farhan", "Imran",
         "Zoya", "Gurpreet", "Harpreet", "Joseph", "Thomas", "Fatima", "Nikhil", "Rohit", "Siddharth", "Tanvi"]
LAST = ["Sharma", "Verma", "Reddy", "Rao", "Menon", "Pillai", "Banerjee", "Chatterjee", "Mukherjee", "Desai",
        "Patel", "Shah", "Mehta", "Joshi", "Kulkarni", "Deshpande", "Singh", "Gill", "Khan", "Qureshi",
        "Fernandes", "D'Souza", "Thomas", "Bhat", "Hegde", "Shetty", "Naidu", "Chowdhury", "Bose", "Malhotra"]
CITIES = {  # city -> (state, region, pincode prefix)
    "Bengaluru": ("Karnataka", "South", "560"), "Chennai": ("Tamil Nadu", "South", "600"),
    "Hyderabad": ("Telangana", "South", "500"), "Kochi": ("Kerala", "South", "682"),
    "Mumbai": ("Maharashtra", "West", "400"), "Pune": ("Maharashtra", "West", "411"),
    "Ahmedabad": ("Gujarat", "West", "380"), "Delhi": ("Delhi", "North", "110"),
    "Jaipur": ("Rajasthan", "North", "302"), "Lucknow": ("Uttar Pradesh", "North", "226"),
    "Kolkata": ("West Bengal", "East", "700"), "Bhubaneswar": ("Odisha", "East", "751"),
    "Mysuru": ("Karnataka", "South", "570"),
}
STREETS = ["MG Road", "Residency Road", "Linking Road", "Park Street", "Anna Salai", "FC Road", "SG Highway",
           "Banjara Hills Road 12", "Lajpat Nagar", "Civil Lines", "Hazratganj", "Saket Nagar", "Indiranagar 2nd Cross"]
PRODUCTS = ["Personal Loan", "Home Loan", "Credit Card", "Two-Wheeler Loan", "Gold Loan"]
RMS = ["Anjali Kapoor", "Rajesh Khanna", "Sunil Shetty", "Mohan Das"]

ground: list[dict] = []


def plant(value: str, type_: str) -> str:
    ground.append({"value": value, "type": type_})
    return value


def phone() -> str:
    return str(rnd.choice("6789")) + "".join(str(rnd.randint(0, 9)) for _ in range(9))


def fmt_phone(p: str) -> str:
    return rnd.choice([
        lambda: f"+91 {p[:5]} {p[5:]}", lambda: f"0{p}", lambda: f"{p[:5]}-{p[5:]}",
        lambda: f"+91-{p[:5]}-{p[5:]}", lambda: p, lambda: f"(+91) {p[:3]} {p[3:6]} {p[6:]}",
    ])()


def aadhaar() -> str:
    base = str(rnd.randint(2, 9)) + "".join(str(rnd.randint(0, 9)) for _ in range(10))
    n = base + verhoeff_check_digit(base)
    return f"{n[:4]} {n[4:8]} {n[8:]}"


def pan(last: str) -> str:
    L = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return "".join(rnd.choice(L) for _ in range(3)) + "P" + last[0].upper() + f"{rnd.randint(1000, 9999)}" + rnd.choice(L)


def dob_fmt(d: date) -> str:
    return rnd.choice([d.isoformat(), d.strftime("%d/%m/%Y"), d.strftime("%d %b %Y")])


def make_people(n: int):
    people, used = [], set()
    while len(people) < n:
        f, l = rnd.choice(FIRST), rnd.choice(LAST)
        if (f, l) in used:
            continue
        used.add((f, l))
        people.append({"first": f, "last": l})
    # Deliberate collisions / tricky identities
    people[0] = {"first": "Ramesh", "last": "Iyer"}
    people[1] = {"first": "Priya", "last": "Nair"}
    people[2] = {"first": "Prakash", "last": "Nair"}      # same initial+surname as Priya -> "P. Nair" ambiguous
    people[3] = {"first": "Arun", "last": "Gupta"}
    people[4] = {"first": "Arun", "last": "Kumar"}         # same first name as Arun Gupta
    people[5] = {"first": "Rohan", "last": "Mysore"}       # surname is also a city
    people[6] = {"first": "Sunita", "last": "Rao", "title": "Dr."}
    people[7] = {"first": "Anil", "last": "D'Souza"}
    people[8] = {"first": "Kiran", "last": "Bedi"}          # Kiran also a common word ("ray of light")
    for p in people:
        c = rnd.choice(list(CITIES))
        p["city"] = c
        p["phone"] = phone()
        p["email"] = f"{p['first'].lower()}.{p['last'].lower().replace(chr(39), '')}{rnd.randint(1, 99)}@" + \
                     rnd.choice(["gmail.com", "yahoo.co.in", "outlook.com", "rediffmail.com"])
        p["dob"] = date(1960, 1, 1) + timedelta(days=rnd.randint(0, 365 * 40))
        p["aadhaar"] = aadhaar()
        p["pan"] = pan(p["last"])
        pin = CITIES[c][2] + f"{rnd.randint(0, 99):03d}"
        p["pincode"] = pin
        p["address"] = f"{rnd.choice(['Flat', 'House No.', '#'])} {rnd.randint(1, 450)}{rnd.choice(['', 'A', 'B'])}, " \
                       f"{rnd.choice(STREETS)}, {c} {pin}"
        p["cust_id"] = f"CUST-{1000 + len([q for q in people if 'cust_id' in q]) + 1}"
        p["full"] = f"{p['first']} {p['last']}"
        for k, t in (("full", "PERSON"), ("phone", "PHONE"), ("email", "EMAIL"), ("aadhaar", "AADHAAR"),
                     ("pan", "PAN"), ("address", "ADDRESS"), ("cust_id", "CUSTID")):
            plant(p[k], t)
    return people


NOTE_TEMPLATES = [
    "Called {name} on {phone_alt}; promised to pay by {d}.",
    "{short} not reachable on registered number. Sent reminder to {email_upper}.",
    "Customer said {other_first} (brother-in-law) will pay. Escalated to {rm}.",
    "Spoke to {name}. Requests EMI restructuring; salary delayed.",
    "Field visit to {address}. Door locked, neighbour Mrs. {neighbour} said family shifted.",
    "{name} ji ne bola kal payment karenge, unka naya number {new_phone} hai.",
    "KYC re-verification: Aadhaar {aadhaar}, PAN {pan} confirmed.",
    "Legal notice drafted by Advocate {lawyer}. Customer disputes late fee.",
    "Paid partial amount via UPI {upi}. Balance pending.",
    "No issues. Auto-debit active.",
    "Complaint: rude collection agent. Customer wants call only on {phone_alt}.",
    "Ref no 123456789012 for settlement letter (not an ID).",
    "{surname_hon} visited {city} branch; asked for statement.",
]


def main():
    people = make_people(60)
    rows = []
    loan_no = 0
    today = date(2026, 11, 30)
    for i, p in enumerate(people):
        n_loans = 3 if i < 3 else rnd.choice([1, 1, 2, 3])
        for j in range(n_loans):
            loan_no += 1
            name = p["full"]
            if p.get("title"):
                name = f"{p['title']} {name}"
            if i == 0 and j == 1:
                name = "R. Iyer"              # variant spelling, same phone -> should link
            if i == 0 and j == 2:
                name = "Iyer, Ramesh"          # surname-first form
            if i == 1 and j == 1:
                name = "Priya  Nair"           # double space
            ph = fmt_phone(p["phone"])
            if i == 9 and j == 0:
                ph = p["email"]               # email typed into the phone column by mistake
            overdue = 0 if rnd.random() < 0.25 else round(rnd.uniform(5_000, 480_000), -2)
            dpd = 0 if overdue == 0 else rnd.randint(1, 210)
            other = rnd.choice(people)
            new_phone = phone()
            acct = f"{rnd.randint(10, 99)}{rnd.randint(10**9, 10**10 - 1)}"
            upi = f"{p['first'].lower()}{rnd.randint(1, 99)}@ok{rnd.choice(['axis', 'sbi', 'icici'])}"
            neighbour = f"{rnd.choice(FIRST)} {rnd.choice(LAST)}"
            lawyer = rnd.choice(["Mehta", "Bhalla", "Saxena"])
            tmpl = NOTE_TEMPLATES[(i + j) % len(NOTE_TEMPLATES)]
            hon = "Mr." if p["first"] not in ("Priya", "Sunita", "Ananya", "Diya", "Saanvi", "Aadhya", "Kavya", "Meera",
                                              "Neha", "Pooja", "Sneha", "Divya", "Lakshmi", "Deepa", "Kavitha",
                                              "Zoya", "Fatima", "Tanvi", "Harpreet") else "Ms."
            note = tmpl.format(
                name=p["first"] if (i + j) % 4 == 0 else p["full"], phone_alt=fmt_phone(p["phone"]),
                d=(today + timedelta(days=rnd.randint(1, 20))).strftime("%d %b"), short=f"{p['first'][0]}. {p['last']}",
                email_upper=p["email"].upper(), other_first=other["first"], rm=rnd.choice(RMS),
                address=p["address"], neighbour=neighbour, new_phone=new_phone, aadhaar=p["aadhaar"], pan=p["pan"],
                lawyer=lawyer, upi=upi, surname_hon=f"{hon} {p['last']}", city=p["city"],
            )
            if "{new_phone}" in tmpl:
                plant(new_phone, "PHONE")
            if "{upi}" in tmpl:
                plant(upi, "UPI")
            if "{neighbour}" in tmpl:
                plant(neighbour, "PERSON")
            if i == 1 and j == 0:
                note = "Spoke to P. Nair about both loans; unclear if Priya or Prakash."  # ambiguous variant
            if i == 5 and j == 0:
                note = "Rohan Mysore moved from Mysore to Pune; wants branch transfer."
            if i == 8 and j == 0:
                note = "Kiran said a kiran of hope: will clear dues after Diwali bonus. Contact kiran.bedi@example.org"
                plant("kiran.bedi@example.org", "EMAIL")
            rows.append({
                "Customer ID": p["cust_id"], "Customer Name": name, "Mobile": ph, "Email": p["email"],
                "DOB": dob_fmt(p["dob"]), "Address": p["address"], "City": p["city"],
                "State": CITIES[p["city"]][0], "Region": CITIES[p["city"]][1], "Pincode": p["pincode"],
                "Aadhaar": p["aadhaar"], "PAN": p["pan"], "Loan Account No": acct,
                "Product": rnd.choice(PRODUCTS), "Overdue Amount (INR)": overdue, "Days Past Due": dpd,
                "Last Payment Date": (today - timedelta(days=rnd.randint(0, 200))).isoformat(),
                "Status": "Current" if dpd == 0 else ("NPA" if dpd > 90 else "Overdue"),
                "Relationship Manager": rnd.choice(RMS), "Collection Notes": note,
            })
            plant(acct, "ACCOUNT")
    for rm in RMS:
        plant(rm, "PERSON")
    for r in rows:
        if r["Customer Name"] in ("R. Iyer", "Iyer, Ramesh", "Priya  Nair"):
            plant(r["Customer Name"], "PERSON")

    import pandas as pd

    df = pd.DataFrame(rows)
    df.loc[df.sample(5, random_state=1).index, "Email"] = None  # missing values
    df.to_excel(OUT / "customers.xlsx", index=False)
    df.to_csv(OUT / "customers.csv", index=False)

    # Bonus: a DOCX complaint log
    import docx

    d = docx.Document()
    d.add_heading("Customer complaint log — November 2026 (synthetic)", 1)
    for p in people[:12]:
        d.add_paragraph(
            f"{p['full']} ({fmt_phone(p['phone'])}, {p['email']}) complained that the agent visited "
            f"{p['address']} after 8pm. Wants written apology. Aadhaar on file {p['aadhaar']}."
        )
    d.save(OUT / "complaints.docx")

    seen, uniq = set(), []
    for g in ground:
        k = (g["value"], g["type"])
        if k not in seen:
            seen.add(k)
            uniq.append(g)
    (OUT / "ground_truth.json").write_text(json.dumps(uniq, indent=1, ensure_ascii=False))
    print(f"rows={len(df)} customers={len(people)} planted_values={len(uniq)}")


if __name__ == "__main__":
    main()
