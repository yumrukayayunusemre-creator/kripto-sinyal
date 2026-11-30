"""Kağıt üzerinde canlı izleme — S2: SMA 50 trend filtresi (spot, ilk 10, eşit risk).

Araştırma: scalp-bot/arastirma (ön kayıt tur 2). Gerçek para yok; sanal portföy.
Kurallar (araştırmayla birebir):
  - Evren: her ayın 1'inde, önceki 30 günün spot USDT hacmine göre ilk 10 (stable/wrapped/kaldıraçlı hariç, yaş >= 90 gün)
  - Sinyal: kapanış > SMA50*1.01 → long; < SMA50*0.99 → nakit; arada → önceki durum
  - Ağırlık: 1/σ60 (evren içinde toplam 1) × durum; işlem yalnız durum değişince veya ayın 1'inde
  - Maliyet: komisyon 10 bp + kayma (BTC/ETH 1 bp, diğer 3 bp), tek yön
Çalışma: her tetiklemede; son kapanmış günlük mum işlendiyse hemen çıkar. Kaçırılan günleri sırayla işler.
"""
import json, os, sys, datetime as dt
import numpy as np
import pandas as pd
import requests
from notifier import send_telegram

KLASOR = os.environ.get("KAGIT_KLASOR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "kagit"))
DURUM = os.path.join(KLASOR, "durum.json")
GUNLUK = os.path.join(KLASOR, "gunluk.csv")
BASLANGIC = pd.Timestamp(os.environ.get("KAGIT_BASLANGIC", "2026-11-30"))   # bu günün kapanışında pozisyonlar kurulur; P&L 1 Aralık'tan
API = "https://data-api.binance.vision/api/v3"
HARIC = {"USDC", "BUSD", "TUSD", "USDP", "PAX", "DAI", "FDUSD", "USDE", "PYUSD", "EUR", "GBP", "AUD", "TRY", "BRL",
         "UST", "USTC", "SUSD", "AEUR", "EURI", "XUSD", "BFUSD", "RLUSD", "USD1", "PAXG", "XAUT", "WBTC", "WBETH", "BETH"}
KOMISYON, KAYMA = 10e-4, {"BTCUSDT": 1e-4, "ETHUSDT": 1e-4}
KAYMA_DIGER = 3e-4
ADAY_SAYISI = 40


def _haric(sym):
    b = sym[:-4]
    return b in HARIC or any(b.endswith(s) and len(b) > len(s) for s in ("UP", "DOWN", "BULL", "BEAR"))


def adaylar():
    info = requests.get(f"{API}/exchangeInfo", params={"permissions": "SPOT"}, timeout=30).json()
    aktif = {s["symbol"] for s in info["symbols"] if s["status"] == "TRADING" and s["quoteAsset"] == "USDT"}
    tick = requests.get(f"{API}/ticker/24hr", timeout=30).json()
    t = sorted((x for x in tick if x["symbol"] in aktif and not _haric(x["symbol"])), key=lambda x: -float(x["quoteVolume"]))
    return [x["symbol"] for x in t[:ADAY_SAYISI]]


def gunluk(sym, limit=400):
    k = requests.get(f"{API}/klines", params={"symbol": sym, "interval": "1d", "limit": limit}, timeout=30).json()
    df = pd.DataFrame(k).iloc[:, [0, 4, 7]]
    df.columns = ["t", "close", "qvol"]
    t = pd.to_numeric(df["t"])
    t = t.where(t < 1e14, t // 1000)
    df.index = pd.to_datetime(t, unit="ms").dt.normalize()
    return df[["close", "qvol"]].astype(float)


KAYMA_CSV = os.path.join(KLASOR, "kayma.csv")
NOTIONALLER = (1_000, 10_000, 100_000)


def kayma_olc(sym, yon):
    """Gerçek emir defterinden piyasa emri kayması (baz puan, orta fiyata göre) — farklı işlem büyüklükleri için."""
    try:
        d = requests.get(f"{API}/depth", params={"symbol": sym, "limit": 1000}, timeout=15).json()
        bids = [(float(p), float(q)) for p, q in d["bids"]]
        asks = [(float(p), float(q)) for p, q in d["asks"]]
        orta = (bids[0][0] + asks[0][0]) / 2
        taraf = asks if yon == "AL" else bids
        sonuc = {"spread_bp": (asks[0][0] - bids[0][0]) / orta * 1e4}
        for n in NOTIONALLER:
            kalan, maliyet, miktar = n, 0.0, 0.0
            for p, q in taraf:
                al = min(kalan, p * q)
                maliyet += al
                miktar += al / p
                kalan -= al
                if kalan <= 0:
                    break
            sonuc[f"kayma_bp_{n}"] = (abs(maliyet / miktar - orta) / orta * 1e4) if kalan <= 0 else None
        return sonuc
    except Exception as e:  # noqa
        print("kayma ölçülemedi", sym, e)
        return None


def evren(C, Q, gun):
    ay_bas = gun.replace(day=1)
    h = Q.loc[:ay_bas - pd.Timedelta(days=1)].tail(30).sum(min_count=20)
    ilk = C.apply(lambda c: c.first_valid_index())
    yas = (ay_bas - ilk).dt.days
    aktif = C.loc[:ay_bas].tail(2).notna().all()
    uygun = h.notna() & (yas >= 90) & aktif
    return list(h[uygun].sort_values(ascending=False).index[:10])


def main():
    os.makedirs(KLASOR, exist_ok=True)
    son_kapanmis = pd.Timestamp(dt.datetime.now(dt.timezone.utc).date()) - pd.Timedelta(days=1)
    durum = json.load(open(DURUM)) if os.path.exists(DURUM) else None
    if durum and pd.Timestamp(durum["son_gun"]) >= son_kapanmis:
        return
    if son_kapanmis < BASLANGIC:
        print("kağıt izleme henüz başlamadı")
        return

    semboller = adaylar()
    if durum:
        semboller = sorted(set(semboller) | set(durum["w"]) | set(durum.get("evren", [])))
    veri = {s: gunluk(s) for s in semboller}
    C = pd.DataFrame({s: d["close"] for s, d in veri.items()}).sort_index()
    Q = pd.DataFrame({s: d["qvol"] for s, d in veri.items()}).sort_index()
    C, Q = C.loc[:son_kapanmis], Q.loc[:son_kapanmis]
    sma = C.rolling(50, min_periods=50).mean()
    ust, alt = C > sma * 1.01, C < sma * 0.99
    poz = pd.DataFrame(np.nan, index=C.index, columns=C.columns)
    poz[ust] = 1.0
    poz[alt & ~ust] = 0.0
    poz = poz.ffill().fillna(0.0)
    vol = (C / C.shift(1) - 1).rolling(60, min_periods=20).std()

    if durum is None:
        durum = {"son_gun": str((BASLANGIC - pd.Timedelta(days=1)).date()), "deger": 1.0, "w": {}, "evren": [], "evren_ay": "",
                 "btc_baslangic": float(C.loc[BASLANGIC, "BTCUSDT"]), "baslangic": str(BASLANGIC.date())}

    gunler = [g for g in C.index if g > pd.Timestamp(durum["son_gun"])]
    satirlar, mesajlar, kayma_satirlari = [], [], []
    for g in gunler:
        onceki = g - pd.Timedelta(days=1)
        w = {k: v for k, v in durum["w"].items()}
        # 1) günün getirisi
        gun_get = 0.0
        if w:
            r = {s: (C.at[g, s] / C.at[onceki, s] - 1) if s in C and pd.notna(C.at[g, s]) and pd.notna(C.at[onceki, s]) else 0.0 for s in w}
            gun_get = sum(w[s] * r[s] for s in w)
            toplam = 1 + gun_get
            w = {s: w[s] * (1 + r[s]) / toplam for s in w}
        durum["deger"] *= 1 + gun_get
        # 2) evren ve hedefler
        ay = g.strftime("%Y-%m")
        ay_basi = g.day == 1 or durum["evren_ay"] != ay
        if ay_basi:
            durum["evren"], durum["evren_ay"] = evren(C, Q, g), ay
        ev = durum["evren"]
        ters = (1 / vol.loc[g, ev]).replace([np.inf], np.nan).dropna()
        risk = (ters / ters.sum()) if len(ters) else pd.Series(dtype=float)
        hedef = {s: float(risk.get(s, 0.0) * poz.at[g, s]) for s in ev}
        islemler, maliyet = [], 0.0
        for s in sorted(set(hedef) | set(w)):
            eski, yeni = w.get(s, 0.0), hedef.get(s, 0.0)
            degisti = s in poz and onceki in poz.index and poz.at[g, s] != poz.at[onceki, s]
            if not (ay_basi or degisti or s not in ev):
                continue
            if abs(yeni - eski) > 1e-6:
                maliyet += abs(yeni - eski) * (KOMISYON + KAYMA.get(s, KAYMA_DIGER))
                if (eski == 0) != (yeni == 0):
                    islemler.append(f"{s[:-4]} {'AL' if yeni > eski else 'SAT'}")
                # yalnız güncel gün için gerçek defter ölçülebilir (geçmiş günlerin defteri yok)
                if g == son_kapanmis:
                    k = kayma_olc(s, "AL" if yeni > eski else "SAT")
                    if k:
                        varsayim = KAYMA.get(s, KAYMA_DIGER) * 1e4
                        kayma_satirlari.append({"tarih": str(g.date()), "olcum_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M"),
                                                "sembol": s, "yon": "AL" if yeni > eski else "SAT", "varsayim_bp": varsayim,
                                                **{a: (round(b, 3) if b is not None else None) for a, b in k.items()}})
                w[s] = yeni
        durum["deger"] *= 1 - maliyet
        durum["w"] = {s: v for s, v in w.items() if v > 1e-9}
        durum["son_gun"] = str(g.date())
        btc_top = C.at[g, "BTCUSDT"] / durum["btc_baslangic"] - 1
        maruz = sum(durum["w"].values())
        satirlar.append({"tarih": str(g.date()), "deger": round(durum["deger"], 6), "gun_getiri": round(gun_get, 6),
                         "maliyet": round(maliyet, 6), "btc_toplam": round(btc_top, 6), "maruziyet": round(maruz, 4),
                         "islemler": "; ".join(islemler)})
        if g > BASLANGIC:
            poz_txt = ", ".join(f"{s[:-4]} %{v*100:.0f}" for s, v in sorted(durum["w"].items(), key=lambda x: -x[1])) or "yok"
            mesajlar.append(
                f"📄 <b>Kağıt izleme · S2 (SMA50 trend)</b> — {g.date()}\n"
                f"Gün: {gun_get*100:+.2f}% · Toplam: {(durum['deger']-1)*100:+.2f}% · BTC al-tut: {btc_top*100:+.2f}%\n"
                f"Pozisyon: {poz_txt} · Nakit %{(1-maruz)*100:.0f}\n"
                + (f"İşlem: {', '.join(islemler)}\n" if islemler else "")
                + "<i>Sanal portföy, gerçek para yok.</i>")
        else:
            poz_txt = ", ".join(f"{s[:-4]} %{v*100:.0f}" for s, v in sorted(durum["w"].items(), key=lambda x: -x[1])) or "yok"
            mesajlar.append(f"📄 <b>Kağıt izleme başladı · S2 (SMA50 trend)</b>\nBaşlangıç pozisyonu ({g.date()} kapanışı): {poz_txt} · Nakit %{(1-maruz)*100:.0f}\n"
                            f"Evren: {', '.join(s[:-4] for s in ev)}\n<i>3 ay sürecek; gerçek para yok.</i>")

    yeni = pd.DataFrame(satirlar)
    if os.path.exists(GUNLUK):
        yeni = pd.concat([pd.read_csv(GUNLUK), yeni], ignore_index=True)
    yeni.to_csv(GUNLUK, index=False)
    if kayma_satirlari:
        k = pd.DataFrame(kayma_satirlari)
        if os.path.exists(KAYMA_CSV):
            k = pd.concat([pd.read_csv(KAYMA_CSV), k], ignore_index=True)
        k.to_csv(KAYMA_CSV, index=False)
        for r in kayma_satirlari:
            if r.get("kayma_bp_10000") is not None and r["kayma_bp_10000"] > r["varsayim_bp"]:
                mesajlar.append(f"⚠️ {r['sembol']} {r['yon']}: gerçek defterde 10.000$'lık emir kayması {r['kayma_bp_10000']:.1f} bp, "
                                f"araştırma varsayımı {r['varsayim_bp']:.0f} bp.")
    json.dump(durum, open(DURUM, "w"), indent=1)
    for m in mesajlar[-3:]:   # birikmiş günlerde en fazla son 3 mesaj
        send_telegram(m)


if __name__ == "__main__":
    main()
