"""Scalping botunun loglardaki BÜTÜN onaylı sinyallerini (açılan + atlanan) geçmiş 1 dakikalık
spot fiyatlarla, botun kendi kurallarıyla yeniden oynatır.

Botun kuralı (main.py):  giriş = onay mumunun kapanışı
  mesafe = max(2 × ATR(14, 1dk), giriş × %0,8);  stop = giriş ∓ mesafe;  hedef = giriş ± 1,5 × mesafe
  120 dakika içinde ikisine de değmezse 120. dakikanın kapanışından çıkış.
  Aynı 1dk mumda ikisi birden görülürse temkinli olarak stop sayılır.
Komisyon: %0,05 giriş + %0,05 çıkış (taker) = pozisyon büyüklüğünün %0,1'i.

Fiyat kaynağı: data.binance.vision aylık 1m spot mum arşivleri (bot da spot fiyatla çalışıyordu).
Çıktı: scalp_analiz/sonuclar.csv.gz
"""
import io
import sys
import time
import urllib.parse
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import requests

HERE = Path(__file__).parent
TIMEOUT_MIN = 120
FEE_PCT = 0.10


def load_month(sym, ym):
    url = f"https://data.binance.vision/data/spot/monthly/klines/{urllib.parse.quote(sym)}/1m/{urllib.parse.quote(sym)}-1m-{ym}.zip"
    for _ in range(3):
        try:
            r = requests.get(url, timeout=60)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            z = zipfile.ZipFile(io.BytesIO(r.content))
            df = pd.read_csv(z.open(z.namelist()[0]), header=None, usecols=range(6))
            df.columns = ["ot", "o", "h", "l", "c", "v"]
            if df.ot.iloc[0] > 1e14:  # mikro saniye
                df["ot"] = df.ot // 1000
            return df
        except Exception as e:
            err = e
            time.sleep(2)
    print("[hata]", sym, ym, err)
    return None


def load_api(sym, start_ms, end_ms):
    rows, cur = [], start_ms
    while cur < end_ms:
        r = requests.get("https://data-api.binance.vision/api/v3/klines",
                         params={"symbol": sym, "interval": "1m", "startTime": cur, "limit": 1000}, timeout=30)
        if r.status_code != 200:
            break
        part = r.json()
        if not part:
            break
        rows += [x[:6] for x in part]
        cur = part[-1][0] + 60_000
        time.sleep(0.05)
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["ot", "o", "h", "l", "c", "v"]).astype(float)
    df["ot"] = df.ot.astype("int64")
    return df


def klines(sym, months, start_ms, end_ms):
    parts = [p for p in (load_month(sym, m) for m in months) if p is not None]
    df = pd.concat(parts) if parts else None
    if df is None or df.ot.min() > start_ms + 3_600_000:
        df = load_api(sym, start_ms, end_ms)
    if df is None:
        return None
    df = df.drop_duplicates("ot").sort_values("ot").reset_index(drop=True)
    return df


def atr(df, n=14):
    pc = df.c.shift()
    tr = pd.concat([df.h - df.l, (df.h - pc).abs(), (df.l - pc).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / n, adjust=False).mean()


def simulate(df, a, i, d):
    c, h, l = df.c.to_numpy(), df.h.to_numpy(), df.l.to_numpy()
    entry = c[i]
    dist = max(2.0 * a[i], entry * 0.008)
    sl, tp = entry - d * dist, entry + d * 1.5 * dist
    end = min(i + TIMEOUT_MIN, len(df) - 1)
    res, exit_p, mins = "süre doldu", c[end], end - i
    for j in range(i + 1, end + 1):
        hit_sl = l[j] <= sl if d > 0 else h[j] >= sl
        hit_tp = h[j] >= tp if d > 0 else l[j] <= tp
        if hit_sl:
            res, exit_p, mins = "stop", sl, j - i
            break
        if hit_tp:
            res, exit_p, mins = "hedef", tp, j - i
            break
    R = d * (exit_p - entry) / dist
    dist_pct = dist / entry * 100
    return {"giris": entry, "mesafe_yuzde": dist_pct, "sonuc": res, "R": R, "komisyon_R": FEE_PCT / dist_pct,
            "net_R": R - FEE_PCT / dist_pct, "sure_dk": mins, "tamam": end - i >= TIMEOUT_MIN or res != "süre doldu"}


def main():
    sig = pd.read_csv(HERE / "sinyaller.csv.gz", parse_dates=["t"])
    db = pd.read_csv(HERE / "db_ornek.csv")
    db["zaman"] = pd.to_datetime(db.zaman, format="ISO8601")
    start = sig.t.min() - pd.Timedelta(days=1)
    end = sig.t.max() + pd.Timedelta(hours=4)
    start_ms, end_ms = int(start.timestamp() * 1000), int(end.timestamp() * 1000)
    months = sorted({p.strftime("%Y-%m") for p in pd.date_range(start, end, freq="D")})
    syms = sorted(set(sig.sym) | set(db.coin))
    print(f"{len(syms)} coin, aylar: {months}", flush=True)

    with ThreadPoolExecutor(8) as pool:
        data = dict(zip(syms, pool.map(lambda s: klines(s, months, start_ms, end_ms), syms)))
    missing = [s for s, d in data.items() if d is None]
    print(f"Veri yok: {len(missing)} coin {missing[:20]}", flush=True)

    # Saat dilimi kontrolü: veritabanındaki giriş fiyatları hangi kaydırmada mum kapanışlarıyla eşleşiyor?
    best = None
    for off in (-3, 0, 3):
        ok = n = 0
        for _, r in db.iterrows():
            df = data.get(r.coin)
            if df is None:
                continue
            ot = int((r.zaman.floor("min") - pd.Timedelta(minutes=1) - pd.Timedelta(hours=off)).timestamp() * 1000)
            row = df[df.ot == ot]
            if row.empty:
                continue
            n += 1
            ok += abs(row.c.iloc[0] / r.giris - 1) < 0.001
        rate = ok / max(n, 1)
        print(f"saat kaydırma {off:+d}s: {ok}/{n} eşleşme (%{100*rate:.1f})", flush=True)
        if best is None or rate > best[1]:
            best = (off, rate)
    off = best[0]
    print("Kullanılan kaydırma:", off, flush=True)

    out = []
    for sym, g in sig.groupby("sym"):
        df = data.get(sym)
        if df is None:
            continue
        a = atr(df).to_numpy()
        pos = pd.Series(df.index, index=df.ot)
        for _, r in g.iterrows():
            ot = int((r.t.floor("min") - pd.Timedelta(minutes=1) - pd.Timedelta(hours=off)).timestamp() * 1000)
            i = pos.get(ot)
            if i is None or i < 30:
                continue
            out.append({"t": r.t, "sym": sym, "dir": r.dir, "durum": r.durum,
                        **simulate(df, a, int(i), 1 if r.dir == "LONG" else -1)})
    res = pd.DataFrame(out)
    res.to_csv(HERE / "sonuclar.csv.gz", index=False)
    print(f"Bitti: {len(res)}/{len(sig)} sinyal hesaplandı", flush=True)
    print(res.groupby("durum")[["R", "net_R"]].agg(["mean", "size"]).round(3), flush=True)


if __name__ == "__main__":
    sys.exit(main())
