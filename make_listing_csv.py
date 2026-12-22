#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SD出品中切替CSV生成 (GitHub Actions 専用) make_listing_csv_v20261222_1

    対象 : Supabase product_info で research_note に「アップ予定 YYYY-MM-DD」が
           当日分で、phase='出品前'、sd_code がある行のSD品番だけ。
           却下・差し戻しは別スキームで日付かphaseを外す。外れていれば対象にならない。
    処理 :
        1. Drive の最新 product_all CSV を土台にする (全44列をそのまま保つ)
        2. 対象SD品番の全セットの出品状況を 1(出品前) → 2(出品中) に変える
        3. 在庫が全セット0の品番は出さない (在庫ゼロは出品しない)
        4. 土台CSVに無い品番は出さない
    出力 : out_stock/sd_stock_update_YYYYMMDD.csv (既存 sd_upload.py がそのまま上げる)
           out_stock/sd_listing_report_YYYYMMDD.csv
    使い方: python scripts/make_listing_csv.py [--date YYYY-MM-DD]
    環境変数: SUPABASE_URL, SUPABASE_KEY, GOOGLE_TOKEN_JSON, GOOGLE_CREDENTIALS_JSON
"""

import argparse
import csv
import io
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from supabase import create_client

VERSION = "make_listing_csv_v20261222_1"
DRIVE_FOLDER_ID = "1d-oaP53DrREh7Fzy5ga3JE3SP_kkp2jm"
OUT_DIR = "out_stock"
JST = timezone(timedelta(hours=9))


def google_credentials():
    token_info = json.loads(os.environ["GOOGLE_TOKEN_JSON"])
    client_info = json.loads(os.environ["GOOGLE_CREDENTIALS_JSON"])
    client = client_info.get("installed") or client_info.get("web") or {}
    creds = Credentials(
        token=token_info.get("access_token") or token_info.get("token"),
        refresh_token=token_info.get("refresh_token"),
        token_uri=client.get("token_uri", "https://oauth2.googleapis.com/token"),
        client_id=client.get("client_id"),
        client_secret=client.get("client_secret"),
        scopes=token_info.get("scope", "").split() or None,
    )
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    return creds


def fetch_all(sb, table, columns):
    rows, offset = [], 0
    while True:
        data = sb.table(table).select(columns).range(offset, offset + 999).execute().data or []
        rows.extend(data)
        if len(data) < 1000:
            return rows
        offset += 1000


def col_index(header, prefix):
    for i, h in enumerate(header):
        if h.startswith(prefix):
            return i
    raise RuntimeError(f"土台CSVに列がありません: {prefix}")


def main():
    print(f"=== {VERSION} 開始 ===")
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="対象日 YYYY-MM-DD (既定: 当日JST)")
    args = ap.parse_args()
    target = args.date or datetime.now(JST).strftime("%Y-%m-%d")
    print(f"対象日: {target}")

    sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"])
    rows = fetch_all(sb, "product_info", "code_ne,brand_name,sd_code,sd_set_no,phase,research_note")
    pat = re.compile(r"アップ予定\s*" + re.escape(target))
    targets = {}
    for r in rows:
        if r.get("phase") == "出品前" and r.get("sd_code") and pat.search(r.get("research_note") or ""):
            targets.setdefault(str(r["sd_code"]), r.get("brand_name") or "")
    print(f"対象SD品番: {len(targets)}件 {sorted(targets)}")

    os.makedirs(OUT_DIR, exist_ok=True)
    report = []
    if not targets:
        print("当日の対象がありません。終了します。")
        return

    drive = build("drive", "v3", credentials=google_credentials())
    files = drive.files().list(
        q=f"'{DRIVE_FOLDER_ID}' in parents and name contains 'product_all' and trashed = false",
        fields="files(id,name,modifiedTime)", orderBy="modifiedTime desc", pageSize=1,
    ).execute().get("files", [])
    if not files:
        raise RuntimeError("Driveに product_all のCSVがありません")
    print(f"土台CSV: {files[0]['name']}")
    buf = io.BytesIO()
    dl = MediaIoBaseDownload(buf, drive.files().get_media(fileId=files[0]["id"]))
    done = False
    while not done:
        _, done = dl.next_chunk()
    csv_rows = [r for r in csv.reader(io.StringIO(buf.getvalue().decode("cp932"))) if r]
    header, body = csv_rows[0], csv_rows[1:]
    i_sd = col_index(header, "SD品番")
    i_status = col_index(header, "出品状況")
    i_stock = col_index(header, "在庫数")
    i_name = col_index(header, "商品名")

    out_rows = []
    for sd_code in sorted(targets):
        sets = [r for r in body if r[i_sd] == sd_code]
        if not sets:
            report.append([sd_code, targets[sd_code], "", "除外: 土台CSVに無い"])
            print(f"除外 {sd_code}: 土台CSVに無い")
            continue
        stock = sum(int(r[i_stock] or 0) for r in sets)
        if stock <= 0:
            report.append([sd_code, targets[sd_code], sets[0][i_name], "除外: 在庫ゼロ"])
            print(f"除外 {sd_code}: 在庫ゼロ")
            continue
        for r in sets:
            row = list(r)
            row[i_status] = "2"
            out_rows.append(row)
        report.append([sd_code, targets[sd_code], sets[0][i_name], f"出品中へ ({len(sets)}セット、在庫{stock})"])
        print(f"対象 {sd_code} {targets[sd_code]} {len(sets)}セット 在庫{stock}")

    if out_rows:
        path = os.path.join(OUT_DIR, f"sd_stock_update_{target.replace('-', '')}.csv")
        with open(path, "w", encoding="cp932", errors="replace", newline="") as fp:
            w = csv.writer(fp, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
            w.writerow(header)
            w.writerows(out_rows)
        print(f"出力: {path} ({len(out_rows)}行)")
    with open(os.path.join(OUT_DIR, f"sd_listing_report_{target.replace('-', '')}.csv"),
              "w", encoding="utf-8-sig", newline="") as fp:
        w = csv.writer(fp)
        w.writerow(["SD品番", "代表コード", "商品名", "扱い"])
        w.writerows(report)
    print(f"=== {VERSION} 完了 ===")


if __name__ == "__main__":
    main()
