import os, datetime as dt
import pandas as pd
import mysql.connector
from google.cloud import secretmanager
from googleapiclient.discovery import build
import google.auth

SHEET_ID   = os.environ["SHEET_ID"]                 # passed by Cloud Build trigger
SHEET_TAB  = os.environ.get("SHEET_TAB", "PR_Import")

# Always import & update since this fixed date (env wins if provided)
START_FROM = os.environ.get("START_FROM", "2023-01-01 00:00:00")  # UTC

# Corrected supplier exclusion list
SUPPLIERS_EXCLUDE = [
    "Import",
    "BAIPL (supplier)",
    "In-house",
    "Bajaj Autotronix D64",   # <-- updated
    "BCPL D64 Gurgaon",
    "BCPL Mayapuri",
]

def secret(name: str) -> str:
    client = secretmanager.SecretManagerServiceClient()
    proj = os.environ["GCP_PROJECT"]
    res = f"projects/{proj}/secrets/{name}/versions/latest"
    return client.access_secret_version(request={"name": res}).payload.data.decode()

DB_CFG = {
    "host":     secret("ERP_DB_HOST"),
    "port":     int(secret("ERP_DB_PORT")),
    "database": secret("ERP_DB_NAME"),
    "user":     secret("ERP_DB_USER"),
    "password": secret("ERP_DB_PASS"),
    "ssl_ca":   None
}

try:
    ca = secret("ERP_DB_CA_PEM")
    if ca.strip():
        ca_path = "/tmp/ca.pem"
        with open(ca_path,"w") as f: f.write(ca)
        DB_CFG["ssl_ca"] = ca_path
except Exception:
    pass

SQL = f"""
SELECT
  pr.name AS pr_id, pr.docstatus AS pr_docstatus, pr.supplier_name, pr.supplier,
  pr.is_return, pr.posting_date, pr.creation AS created_on,
  pri.name AS pri_id, pri.item_code, pri.item_name, pri.description AS item_desc,
  COALESCE(pri.received_qty, pri.qty) AS received_qty,
  pri.uom, pri.stock_uom, pri.conversion_factor, pri.rate,
  pri.accepted_warehouse, pri.purchase_order, pri.schedule_date AS required_by
FROM `tabPurchase Receipt` pr
JOIN `tabPurchase Receipt Item` pri ON pri.parent = pr.name
WHERE pr.docstatus = 1
  AND pr.is_return = 0
  AND pr.creation >= %s
  AND pri.rate > 0
  AND pri.purchase_order IS NOT NULL
  AND (pr.supplier IS NULL OR pr.supplier NOT IN ({",".join(["%s"]*len(SUPPLIERS_EXCLUDE))}))
ORDER BY pr.creation DESC, pr.name, pri.name
"""

HEADERS = [
  "Sr","ID","docstatus","Supplier Name","Date","Is Return",
  "Item Code (Purchase Receipt Item)","Item Name (Purchase Receipt Item)",
  "Description (Purchase Receipt Item)","Received Quantity (Purchase Receipt Item)",
  "UOM (Purchase Receipt Item)","Stock UOM (Purchase Receipt Item)",
  "Conversion Factor (Purchase Receipt Item)","Rate (Purchase Receipt Item)",
  "Accepted Warehouse (Purchase Receipt Item)","Purchase Order (Purchase Receipt Item)",
  "Required By (Purchase Receipt Item)"
]

def _docstatus_text(n): return "Submitted" if n==1 else ("Draft" if n==0 else ("Cancelled" if n==2 else str(n)))

def fetch_df():
    # Always query from fixed START_FROM date
    start = START_FROM
    params = [start] + SUPPLIERS_EXCLUDE
    conn = mysql.connector.connect(**DB_CFG)
    try:
        df = pd.read_sql(SQL, conn, params=params)
    finally:
        conn.close()
    if df.empty: return df
    return pd.DataFrame({
        "Sr": range(1, len(df)+1),
        "ID": df["pr_id"],
        "docstatus": df["pr_docstatus"].map(_docstatus_text),
        "Supplier Name": df["supplier_name"].fillna(df["supplier"]).fillna(""),
        "Date": df["created_on"].astype(str).fillna(""),
        "Is Return": df["is_return"].apply(lambda x: "Yes" if int(x or 0)==1 else "No"),
        "Item Code (Purchase Receipt Item)": df["item_code"].fillna(""),
        "Item Name (Purchase Receipt Item)": df["item_name"].fillna(""),
        "Description (Purchase Receipt Item)": df["item_desc"].fillna(""),
        "Received Quantity (Purchase Receipt Item)": df["received_qty"],
        "UOM (Purchase Receipt Item)": df["uom"].fillna(""),
        "Stock UOM (Purchase Receipt Item)": df["stock_uom"].fillna(""),
        "Conversion Factor (Purchase Receipt Item)": df["conversion_factor"],
        "Rate (Purchase Receipt Item)": df["rate"],
        "Accepted Warehouse (Purchase Receipt Item)": df["accepted_warehouse"].fillna(""),
        "Purchase Order (Purchase Receipt Item)": df["purchase_order"].fillna(""),
        "Required By (Purchase Receipt Item)": df["required_by"].astype(str).fillna("")
    })

def ensure_tab(svc):
    ss = svc.spreadsheets().get(spreadsheetId=SHEET_ID).execute()
    have = {s["properties"]["title"] for s in ss.get("sheets", [])}
    if SHEET_TAB not in have:
        svc.spreadsheets().batchUpdate(
            spreadsheetId=SHEET_ID,
            body={"requests": [{"addSheet":{"properties":{"title": SHEET_TAB}}}]}
        ).execute()

def write_sheet(df, svc):
    # Full refresh: clears tab then writes header + rows
    svc.spreadsheets().values().clear(spreadsheetId=SHEET_ID, range=f"{SHEET_TAB}!A:Z").execute()
    values = [HEADERS] + (df.astype(object).where(pd.notnull(df), "").values.tolist() if not df.empty else [])
    svc.spreadsheets().values().update(
        spreadsheetId=SHEET_ID, range=f"{SHEET_TAB}!A1",
        valueInputOption="RAW", body={"values": values}
    ).execute()

def run_etl(request=None):
    creds, _ = google.auth.default(scopes=[
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ])
    svc = build("sheets","v4",credentials=creds, cache_discovery=False)
    df = fetch_df()
    ensure_tab(svc)
    write_sheet(df, svc)
    return ("OK", 200)

if __name__ == "__main__":
    run_etl(None)
