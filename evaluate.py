"""Kaydedilen sinyallerin sonradan ne olduğunu ölçer.

Her sinyal için sinyal mumunun kapanış fiyatından itibaren:
  - 15 dk, 1 saat, 4 saat sonraki getiri (sinyal yönüne göre: + = sinyal doğru)
  - 4 saat içinde önce hedefe mi (3×ATR) yoksa stopa mı (1.5×ATR) değdi
  - 4 saat içindeki en iyi (MFE) ve en kötü (MAE) hareket
Ayrıca karşılaştırma için "rastgele giriş" tabanı: aynı coinlerde her saat başı AL ve SAT.

Çıktılar: kayitlar/analiz/*.csv.gz
Kullanım: python evaluate.py
"""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

import indicators as ind
from data import get_klines

ROOT = Path(__file__).parent
OUT = ROOT / "kayitlar" / "analiz"
HORIZONS = {"15dk": 3, "1s": 12, "4s": 48}  # 5 dakikalık mum sayısı
TP_ATR, SL_ATR, WINDOW = 3.0, 1.5, 48


def load_signals():
    files_c = sorted((ROOT / "kayitlar").glob("sinyaller_*.csv"))
    files_s = sorted((ROOT / "kayitlar").glob("strateji_sinyalleri_*.csv"))
    comb = pd.concat([pd.read_csv(f) for f in files_c], ignore_index=True) if files_c else pd.DataFrame()
    single = pd.concat([pd.read_csv(f) for f in files_s], ignore_index=True) if files_s else pd.DataFrame()
    comb = comb[comb["periyot"] == "5m"].drop_duplicates(["mum_zamani_utc", "coin", "yon"])
    single = single[single["periyot"] == "5m"].drop_duplicates(["mum_zamani_utc", "coin", "strateji", "yon"])
    return comb, single


def outcomes(df, atr, idx, direction):
    """idx: sinyal mumunun konumu; direction +1 AL / -1 SAT."""
    close, high, low = df["close"].to_numpy(), df["high"].to_numpy(), df["low"].to_numpy()
    entry = close[idx]
    res = {}
    for name, h in HORIZONS.items():
        j = idx + h
        res[f"getiri_{name}"] = direction * (close[j] / entry - 1) * 100 if j < len(df) else np.nan
    end = min(idx + WINDOW, len(df) - 1)
    if end <= idx:
        res.update(sonuc="veri yok", mfe=np.nan, mae=np.nan)
        return res
    a = atr[idx]
    tp = entry + direction * TP_ATR * a
    sl = entry - direction * SL_ATR * a
    result = "süre doldu"
    for j in range(idx + 1, end + 1):
        hit_tp = high[j] >= tp if direction > 0 else low[j] <= tp
        hit_sl = low[j] <= sl if direction > 0 else high[j] >= sl
        if hit_sl:  # aynı mumda ikisi birden: temkinli olarak stop sayılır
            result = "stop"
            break
        if hit_tp:
            result = "hedef"
            break
    seg_h, seg_l = high[idx + 1:end + 1], low[idx + 1:end + 1]
    if direction > 0:
        mfe, mae = (seg_h.max() / entry - 1) * 100, (seg_l.min() / entry - 1) * 100
    else:
        mfe, mae = (1 - seg_l.min() / entry) * 100, (1 - seg_h.max() / entry) * 100
    res.update(sonuc=result, mfe=mfe, mae=mae, atr_yuzde=a / entry * 100,
               tamamlandi=(idx + WINDOW) < len(df))
    return res


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    comb, single = load_signals()
    coins = sorted(set(comb["coin"]) | set(single["coin"]))
    start = pd.to_datetime(min(comb["mum_zamani_utc"].min(), single["mum_zamani_utc"].min()), utc=True)
    n_candles = int((pd.Timestamp.now(tz="UTC") - start) / pd.Timedelta(minutes=5)) + 260
    print(f"{len(coins)} coin, {len(comb)} kombine, {len(single)} tekil sinyal, {n_candles} mum/coin")

    def fetch(c):
        try:
            return c, get_klines(c, "5m", n_candles)
        except Exception as e:
            print("[atlandı]", c, e)
            return c, None

    with ThreadPoolExecutor(8) as pool:
        klines = {c: d for c, d in pool.map(fetch, coins) if d is not None}

    def evaluate(sig, extra_cols):
        rows = []
        for coin, g in sig.groupby("coin"):
            df = klines.get(coin)
            if df is None:
                continue
            atr = ind.atr(df, 14).to_numpy()
            pos = {t.strftime("%Y-%m-%d %H:%M"): i for i, t in enumerate(df.index)}
            for _, r in g.iterrows():
                i = pos.get(r["mum_zamani_utc"])
                if i is None:
                    continue
                d = 1 if r["yon"] == "AL" else -1
                rows.append({**{c: r[c] for c in extra_cols}, **outcomes(df, atr, i, d)})
        return pd.DataFrame(rows)

    ev_c = evaluate(comb, ["mum_zamani_utc", "coin", "yon", "puan", "rsi", "tetikleyenler", "bildirildi"])
    ev_s = evaluate(single, ["mum_zamani_utc", "coin", "strateji", "yon"])

    # Taban: aynı coinlerde, aynı dönemde her saat başı rastgele AL ve SAT girişleri
    base = []
    for coin, df in klines.items():
        atr = ind.atr(df, 14).to_numpy()
        for i in range(250, len(df) - 1, 12):
            if df.index[i] < start:
                continue
            for d, y in ((1, "AL"), (-1, "SAT")):
                base.append({"mum_zamani_utc": df.index[i].strftime("%Y-%m-%d %H:%M"), "coin": coin, "yon": y,
                             **outcomes(df, atr, i, d)})
    ev_b = pd.DataFrame(base)

    # Piyasa genel gidişi: coinlerin eşit ağırlıklı saatlik getirisi (bağlam için)
    closes = pd.DataFrame({c: d["close"] for c, d in klines.items()})
    closes = closes[closes.index >= start]
    market = (closes / closes.iloc[0]).mean(axis=1).resample("1h").last()

    ev_c.to_csv(OUT / "kombine_sonuclar.csv.gz", index=False)
    ev_s.to_csv(OUT / "tekil_sonuclar.csv.gz", index=False)
    ev_b.to_csv(OUT / "taban_sonuclar.csv.gz", index=False)
    market.rename("piyasa_endeksi").to_csv(OUT / "piyasa_endeksi.csv")
    print(f"Bitti: {len(ev_c)} kombine, {len(ev_s)} tekil, {len(ev_b)} taban satırı")


if __name__ == "__main__":
    main()
