#!/usr/bin/env python3
"""米国の関税表（USITC の HTS）を丸ごと読み、hts.json と status.json に保存する。

GitHub Actions で毎日動かす（.github/workflows/fetch-hts.yml）。
Google のスクリプト（Duty.gs）は、この2つのファイルを読むだけ。

- hts.json   : 関税表の全行（番号・字下げ・説明・通常税率・注記）。中身が変わったときだけ書き換える
               説明と字下げは、Duty.gs が AI にHTS 10桁の案を選ばせるときの候補の一覧に使う
- status.json: 最後に読みに行った日時、成功したか、最後に成功した日時、中身の指紋（sha）。毎回書き換える

追加のインストールは要らない（Python の標準ライブラリだけ）。
"""
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

API = "https://hts.usitc.gov/reststop/exportList"
# hts.usitc.gov は、名乗り方（User-Agent）で接続を断ることがある。curl の名乗り方なら通ると報告されている
UA = os.environ.get("HTS_USER_AGENT", "curl/8.5.0")
MIN_RECORDS = 10000
FORMAT = 2                   # hts.json の形の版。2 = 番号のない見出し行と、説明・字下げも入れる          # これより少なければ、読み方がおかしいとみなして保存しない
HERE = os.path.dirname(os.path.abspath(__file__))


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def get_json(url, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as res:
                return json.loads(res.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if e.code == 403:
                break                     # 断られたときは何度やっても同じ
        except Exception as e:            # 通信の途切れなど
            last = f"{type(e).__name__}: {e}"
        time.sleep(5 * (i + 1))
    raise RuntimeError(f"{last} ({url})")


def as_list(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list):
                return v
    return []


def export(frm, to):
    return as_list(get_json(f"{API}?from={frm}&to={to}&format=JSON&styles=false"))


def fetch_all():
    """まず1回で全部を読む。足りなければ類（2桁）ごとに読む"""
    try:
        recs = export("0101", "9999.99.99.99")
        if len(recs) >= MIN_RECORDS:
            return recs
    except RuntimeError as e:
        if "HTTP 403" in str(e):
            raise
    recs = []
    for ch in range(1, 100):
        cc = f"{ch:02d}"
        try:
            recs.extend(export(f"{cc}01", f"{cc}99.99.99.99"))
        except RuntimeError as e:
            if "HTTP 403" in str(e):
                raise
            if "HTTP 404" not in str(e):
                print(f"類 {cc} を読めませんでした: {e}", file=sys.stderr)
                raise
        time.sleep(1)
    return recs


def footnotes(rec):
    f = rec.get("footnotes") or []
    if not isinstance(f, list):
        f = [f]
    out = []
    for x in f:
        t = x if isinstance(x, str) else (x.get("value") or x.get("text") or "") if isinstance(x, dict) else str(x)
        t = " ".join(str(t).split())
        if t:
            out.append(t)
    return out


def rate_view(recs):
    """税率の変化を見るための形（版1と同じ）。指紋（sha）はこれから作るので、説明が変わっただけでは変化にならない"""
    out = []
    for r in recs:
        no = str(r.get("htsno") or "").strip()
        if not no:
            continue
        item = {"htsno": no, "general": " ".join(str(r.get("general") or "").split())}
        fn = footnotes(r)
        if fn:
            item["footnotes"] = fn
        if no.startswith("9903"):
            item["description"] = " ".join(str(r.get("description") or "").split())[:600]
        out.append(item)
    return out


def full_view(recs):
    """hts.json に保存する形。番号のない見出し行（「Other:」など）も、順番どおりに残す"""
    out = []
    for r in recs:
        no = str(r.get("htsno") or "").strip()
        desc = " ".join(str(r.get("description") or "").split())
        if not no and not desc:
            continue
        item = {"htsno": no, "description": desc[:600 if no.startswith("9903") else 300]}
        ind = r.get("indent")
        if ind is not None and str(ind).strip().lstrip("-").isdigit():
            item["indent"] = int(str(ind).strip())
        if no:
            item["general"] = " ".join(str(r.get("general") or "").split())
            fn = footnotes(r)
            if fn:
                item["footnotes"] = fn
        out.append(item)
    return out


def read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")


def main():
    status_path = os.path.join(HERE, "status.json")
    hts_path = os.path.join(HERE, "hts.json")
    old = read_json(status_path) or {}
    status = {"checked_at": now_iso(), "ok": False, "last_ok_at": old.get("last_ok_at", ""),
              "count": old.get("count", 0), "sha": old.get("sha", ""), "changed_at": old.get("changed_at", ""),
              "error": ""}
    try:
        raw = fetch_all()
        recs = rate_view(raw)
        if len(recs) < MIN_RECORDS:
            raise RuntimeError(f"読めた行が少なすぎます（{len(recs)}行）")
        body = json.dumps(recs, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
        old_hts = read_json(hts_path) or {}
        if sha != old.get("sha") or old_hts.get("format") != FORMAT:
            write_json(hts_path, {"source": API, "format": FORMAT, "sha": sha, "saved_at": now_iso(),
                                  "records": full_view(raw)})
        if sha != old.get("sha"):
            status["changed_at"] = now_iso()
        status.update({"ok": True, "last_ok_at": now_iso(), "count": len(recs), "sha": sha, "format": FORMAT})
    except Exception as e:
        status["error"] = str(e)[:500]
    write_json(status_path, status)
    print(json.dumps(status, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
