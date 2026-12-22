"""Mobilya tasarim ve Instagram otomasyonu.

Komutlar:
  python mobilya.py uret   -> yeni tasarim uretir, Telegram'a onay icin gonderir
  python mobilya.py kontrol -> Telegram'daki "onay" / "ret" cevaplarini isler
"""
import datetime
import difflib
import io
import json
import os
import random
import re
import sys
import time
import urllib.parse

import requests
from PIL import Image

KLASOR = os.path.dirname(os.path.abspath(__file__))
VERI = os.path.join(KLASOR, "data")
TASARIMLAR = os.path.join(VERI, "designs.json")
DURUM = os.path.join(VERI, "state.json")
LOG = os.path.join(VERI, "logs.json")
RESIMLER = os.path.join(KLASOR, "images")

REPO = os.environ.get("GITHUB_REPOSITORY", "volkanbasaran1/Mobil_otomat")
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
def _ayikla(ham, desen):
    """Yanlislikla fazladan satir/bosluk/komut yapistirilmissa gercek degeri bulur."""
    m = re.search(desen, ham or "")
    return m.group(0) if m else (ham or "").strip()


CF_ACCOUNT = _ayikla(os.environ.get("CLOUDFLARE_ACCOUNT_ID", ""), r"[0-9a-fA-F]{32}")
CF_TOKEN = _ayikla(os.environ.get("CLOUDFLARE_API_TOKEN", ""), r"[A-Za-z0-9_-]{35,}")
CF_MODEL = os.environ.get("CLOUDFLARE_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell")
IG_USER = os.environ.get("IG_USER_ID", "")
IG_TOKEN = os.environ.get("IG_ACCESS_TOKEN", "")
YEDEK_METIN = ["gemini-3.8-flash", "gemini-flash-latest", "gemini-2.5-flash"]
YEDEK_RESIM = ["gemini-2.5-flash-image"]
_MODEL_ONBELLEK = {}

KATEGORILER = [
    ("berjer", "armchair"),
    ("kanepe", "sofa"),
    ("puf", "pouf ottoman"),
    ("yemek sandalyesi", "dining chair"),
    ("tekli koltuk", "lounge chair"),
    ("bank", "upholstered bench"),
]
# Gunluk tasarimin esin kaynagi: nadir hayvanlar ve ozgun motifler
ILHAMLAR = [
    "bukalemun", "ahtapot", "pangolin", "aksolotl", "flamingo", "deniz at\u0131", "kaplumbaga", "muhur balig\u0131",
    "kirpi", "baykus", "kelebek", "yusufcuk", "denizanasi", "tavus kusu", "mantar", "eglence parki carki",
    "ay evreleri", "volkanik tas", "deniz kabugu", "kristal kume", "bulut", "yaprak damarlari", "origami turna",
    "pavurya", "lama", "panda", "tukan", "karakurt desenli orumcek agi", "balina kuyrugu", "yengec", "penguen",
    "okyanus dalgasi", "kaktus", "ay cicegi", "salyangoz kabugu", "kurbaga", "zurafa", "ari petegi", "nar",
]


# ---------- yardimcilar ----------
def temizle(metin):
    """Kayda veya mesaja girmeden once tum anahtar/token benzeri seyleri siler."""
    m = str(metin)
    for gizli in (GEMINI_KEY, TG_TOKEN, CF_TOKEN, CF_ACCOUNT, IG_TOKEN):
        if gizli and len(gizli) > 6:
            m = m.replace(gizli, "***")
    m = re.sub(r"key=[^&\s'\"]+", "key=***", m)
    m = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot***", m)
    m = re.sub(r"AIza[0-9A-Za-z_-]{20,}", "***", m)
    m = re.sub(r"(?i)bearer\s+[A-Za-z0-9._-]{10,}", "Bearer ***", m)
    return m


def oku(yol, varsayilan):
    try:
        with open(yol, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return varsayilan


def yaz(yol, veri):
    os.makedirs(os.path.dirname(yol), exist_ok=True)
    with open(yol, "w", encoding="utf-8") as f:
        json.dump(veri, f, ensure_ascii=False, indent=2)


def log(adim, mesaj, hata=False):
    kayitlar = oku(LOG, [])
    kayitlar.append({"zaman": datetime.datetime.utcnow().isoformat() + "Z",
                     "adim": adim, "hata": hata, "mesaj": temizle(mesaj)[:500]})
    yaz(LOG, kayitlar[-500:])
    print(("HATA " if hata else "") + f"[{adim}] {temizle(mesaj)}")


def tg(yontem, **kw):
    r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{yontem}", timeout=60, **kw)
    if r.status_code != 200:
        raise RuntimeError(f"Telegram {yontem} hatasi {r.status_code}: {temizle(r.text[:200])}")
    return r.json()


def chat_id_bul():
    global TG_CHAT
    if TG_CHAT:
        return TG_CHAT
    for u in tg("getUpdates")["result"]:
        m = u.get("message")
        if m:
            TG_CHAT = str(m["chat"]["id"])
    if not TG_CHAT:
        raise RuntimeError("Telegram sohbeti bulunamadi. Botu acip Start'a bastin mi?")
    return TG_CHAT


def mesaj_gonder(metin):
    tg("sendMessage", data={"chat_id": chat_id_bul(), "text": metin})


# ---------- yapay zeka ----------
def _surum(ad):
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", ad)
    return float(m.group(1)) if m else 0.0


def modelleri_sec():
    """Google'dan guncel model listesini ister; metin ve gorsel icin en yenileri secer."""
    if _MODEL_ONBELLEK:
        return _MODEL_ONBELLEK
    metin, resim = [], []
    try:
        r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                         params={"key": GEMINI_KEY, "pageSize": 200}, timeout=30)
        r.raise_for_status()
        for m in r.json().get("models", []):
            ad = m["name"].replace("models/", "")
            if "generateContent" not in m.get("supportedGenerationMethods", []):
                continue
            if any(x in ad for x in ("tts", "live", "audio", "robotics", "computer", "embedding", "customtools")):
                continue
            if "image" in ad:
                resim.append(ad)
            elif "flash" in ad:
                metin.append(ad)
        # en yeni surum once; ayni surumde "lite" sona
        metin.sort(key=lambda a: (any(x in a for x in ("preview", "exp")), -_surum(a), "lite" in a, a))
        resim.sort(key=lambda a: (-_surum(a), a))
        log("model", f"Bulunan metin modelleri: {metin[:6]} | gorsel: {resim[:4]}")
    except Exception as e:  # noqa
        log("model", f"Model listesi alinamadi, yedek liste kullaniliyor: {e}", hata=True)
    ozel_metin = os.environ.get("GEMINI_TEXT_MODEL")
    ozel_resim = os.environ.get("GEMINI_IMAGE_MODEL")
    _MODEL_ONBELLEK["metin"] = ([ozel_metin] if ozel_metin else []) + (metin[:6] or YEDEK_METIN)
    _MODEL_ONBELLEK["resim"] = ([ozel_resim] if ozel_resim else []) + (resim[:3] or YEDEK_RESIM)
    return _MODEL_ONBELLEK


def gemini_metin(istek):
    govde = {"contents": [{"parts": [{"text": istek}]}],
             "generationConfig": {"responseMimeType": "application/json", "temperature": 1.0}}
    son_hata = None
    for model in modelleri_sec()["metin"]:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for deneme in range(2):
            try:
                r = requests.post(url, params={"key": GEMINI_KEY}, json=govde, timeout=40)
            except requests.RequestException as e:
                son_hata = f"{model}: baglanti/zaman asimi ({type(e).__name__})"
                log("metin", son_hata, hata=True)
                time.sleep(5)
                continue
            if r.status_code == 200:
                try:
                    metin = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                    return json.loads(metin)
                except (KeyError, IndexError, json.JSONDecodeError) as e:
                    son_hata = f"{model}: bozuk cevap ({e})"
                    continue
            son_hata = f"{model}: {r.status_code} {r.text[:200]}"
            log("metin", son_hata, hata=True)
            if r.status_code in (429, 500, 503):
                time.sleep(6 * (deneme + 1))
                continue
            break  # 400/403/404 gibi: bu modelle olmaz, siradaki modele gec
    # Google tamamen meshulse Cloudflare'in metin modeline gec
    if CF_ACCOUNT and CF_TOKEN:
        try:
            return cloudflare_metin(istek)
        except Exception as e:  # noqa
            log("metin", f"Cloudflare metin yedegi de basarisiz: {e}", hata=True)
    raise RuntimeError("Gemini metin hatasi: " + str(son_hata))


def cloudflare_metin(istek):
    model = os.environ.get("CLOUDFLARE_TEXT_MODEL", "@cf/meta/llama-3.3-70b-instruct-fp8-fast")
    r = requests.post(
        f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/{model}",
        headers={"Authorization": f"Bearer {CF_TOKEN}"}, timeout=90,
        json={"messages": [
            {"role": "system", "content": "Sadece gecerli JSON dondur, baska hicbir sey yazma."},
            {"role": "user", "content": istek}], "max_tokens": 1500, "temperature": 1.0})
    if r.status_code != 200:
        raise RuntimeError(f"Cloudflare metin {r.status_code}: {temizle(r.text[:200])}")
    cevap = r.json()["result"]["response"]
    if isinstance(cevap, dict):
        return cevap
    m = re.search(r"\{.*\}", cevap, re.S)
    log("metin", "Cloudflare metin modeli kullanildi")
    return json.loads(m.group(0))


def konsept_uret(kategori_tr, kategori_en, ilham, gecmis):
    kacin = "\n".join(f"- {t['isim']} | {t.get('ilham','')} | {t['malzeme']} | {t['renk']}" for t in gecmis[-60:]) or "(yok)"
    istek = f"""Sen odullu, cesur ve yaratici bir mobilya tasarimcisisin. Gorevin NIS ve ozgun bir {kategori_tr} tasarlamak.
Esin kaynagi: {ilham}. Hayvani veya nesneyi birebir taklit etme; formundan, dokusundan, renk gecislerinden ve karakterinden esinlen.
Sonuc piyasada benzeri olmayan, Instagram'da akilda kalan, ama GERCEKTE URETILEBILIR bir oturma mobilyasi olsun:
ahsap/metal iskelet, sunger dolgu, kumas/kadife/bukle/deri kaplama gibi gercek malzemeler kullan. Fantastik veya fiziksel olarak imkansiz formlar olmasin.
Yapisi net olsun: tek bir urun, tum urun gorunur, saglam durus, rahat oturulabilir.

Su tasarimlara BENZEMEMELI:
{kacin}

Sadece su JSON'u dondur:
{{
 "isim": "kisa, akilda kalici Turkce urun adi (ornek: Bukalemun Berjer)",
 "stil": "tasarim stili (kisa)",
 "malzeme": "ana malzemeler",
 "renk": "renk paleti",
 "aciklama": "Instagram icin 3-4 cumlelik sicak, merak uyandiran Turkce aciklama; esin hikayesi, olculer ve konfor ozelligi dahil, abartisiz",
 "hashtagler": ["10-14 adet, # ile baslayan, Turkce ve birkac Ingilizce"],
 "gorsel_prompt": "Ingilizce, ayrintili urun fotografi promptu: tek bir {kategori_en}, {ilham} esinli, fiziksel olarak gercekci, malzeme ve dokusu net, renkleri belirt, sade ve sik bir stüdyo veya minimal oturma odasi ortami, yumusak dogal isik, 3/4 on cephe kamera acisi, tum mobilya gorunur. Yazi, logo, insan, hayvan figuru icermesin."
}}"""
    return gemini_metin(istek)


def tekrar_mi(yeni, gecmis):
    for t in gecmis:
        if difflib.SequenceMatcher(None, yeni["isim"].lower(), t["isim"].lower()).ratio() > 0.8:
            return True
        ayni = sum(yeni[k].lower() == t[k].lower() for k in ("stil", "malzeme", "renk"))
        if ayni == 3:
            return True
    return False


def resim_uret(prompt):
    """Once Gemini'yi, olmazsa ucretsiz Pollinations'i dener. JPEG 4:5 bayt dondurur."""
    import base64
    ham = None
    tam_prompt = prompt + ". Photorealistic interior photography, natural light, high detail, 4:5 portrait."

    # 1) Cloudflare Workers AI (ucretsiz gunluk hak)
    if CF_ACCOUNT and CF_TOKEN:
        for deneme in range(2):
            try:
                r = requests.post(
                    f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/run/{CF_MODEL}",
                    headers={"Authorization": f"Bearer {CF_TOKEN}"},
                    json={"prompt": tam_prompt[:2000], "steps": 8}, timeout=90)
                if r.status_code == 200 and r.json().get("success"):
                    ham = base64.b64decode(r.json()["result"]["image"])
                    break
                log("resim", f"Cloudflare {r.status_code}: {r.text[:200]}", hata=True)
            except Exception as e:  # noqa
                log("resim", f"Cloudflare hata: {e}", hata=True)
            time.sleep(10)
    else:
        log("resim", "Cloudflare anahtarlari yok, atlaniyor", hata=True)

    # 2) Gemini gorsel (ucretsiz planda genelde kapali; 429 gelirse hemen vazgecer)
    if not ham and GEMINI_KEY:
        for model in modelleri_sec()["resim"]:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                r = requests.post(url, params={"key": GEMINI_KEY}, timeout=60, json={
                    "contents": [{"parts": [{"text": tam_prompt}]}],
                    "generationConfig": {"responseModalities": ["IMAGE"]}})
                if r.status_code == 200:
                    for p in r.json()["candidates"][0]["content"]["parts"]:
                        if "inlineData" in p:
                            ham = base64.b64decode(p["inlineData"]["data"])
                            break
                else:
                    log("resim", f"Gemini {model} {r.status_code}", hata=True)
                    if r.status_code == 429:
                        break
            except Exception as e:  # noqa
                log("resim", f"Gemini hata: {e}", hata=True)
            if ham:
                break

    # 3) Pollinations (son care, tek deneme, kisa sure)
    if not ham:
        try:
            url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(tam_prompt) +
                   f"?width=1024&height=1280&nologo=true&seed={random.randint(1, 10**6)}")
            r = requests.get(url, timeout=60)
            if r.status_code == 200 and r.content[:3] != b"<ht":
                ham = r.content
            else:
                log("resim", f"Pollinations {r.status_code}", hata=True)
        except Exception as e:  # noqa
            log("resim", f"Pollinations hata: {e}", hata=True)
    if not ham:
        raise RuntimeError("Hicbir ucretsiz kaynaktan gorsel alinamadi")
    img = Image.open(io.BytesIO(ham)).convert("RGB")
    # 4:5 oranina kirp, 1080x1350 yap
    w, h = img.size
    hedef = 4 / 5
    if w / h > hedef:
        yeni_w = int(h * hedef)
        img = img.crop(((w - yeni_w) // 2, 0, (w - yeni_w) // 2 + yeni_w, h))
    else:
        yeni_h = int(w / hedef)
        img = img.crop((0, (h - yeni_h) // 2, w, (h - yeni_h) // 2 + yeni_h))
    img = img.resize((1080, 1350))
    cikti = io.BytesIO()
    img.save(cikti, "JPEG", quality=92)
    return cikti.getvalue()


# ---------- komutlar ----------
def uret():
    tasarimlar = oku(TASARIMLAR, [])
    bugun = datetime.date.today()
    elle = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
    for t in tasarimlar:
        # Elle calistirildiysa veya bekleyen tasarim eskiyse gecersiz say, yenisini uret
        if t["durum"] == "beklemede" and (elle or t["tarih"] < bugun.isoformat()):
            t["durum"] = "suresi_doldu"
            log("uret", f"Bekleyen tasarim #{t['id']} gecersiz sayildi")
    if any(t["durum"] == "beklemede" for t in tasarimlar):
        mesaj_gonder("Hatirlatma: onay bekleyen bir tasarim var. Cevap olarak 'onay' veya 'ret' yaz.")
        log("uret", "Onay bekleyen tasarim var, yenisi uretilmedi")
        return
    sira = (len(tasarimlar)) % len(KATEGORILER)
    kat_tr, kat_en = KATEGORILER[sira]
    kullanilan = {t.get("ilham") for t in tasarimlar[-30:]}
    secenek = [i for i in ILHAMLAR if i not in kullanilan] or ILHAMLAR
    ilham = random.choice(secenek)
    log("uret", f"Bugunun kategorisi: {kat_tr}, esin kaynagi: {ilham}")
    konsept = None
    for deneme in range(4):
        aday = konsept_uret(kat_tr, kat_en, ilham, tasarimlar)
        if not tekrar_mi(aday, tasarimlar):
            konsept = aday
            break
        log("uret", f"Tekrar tespit edildi, yeniden deneniyor: {aday['isim']}")
    if not konsept:
        raise RuntimeError("4 denemede ozgun konsept uretilemedi")

    jpeg = resim_uret(konsept["gorsel_prompt"])
    no = len(tasarimlar) + 1
    dosya = f"images/{bugun.isoformat()}-{no:04d}.jpg"
    os.makedirs(RESIMLER, exist_ok=True)
    with open(os.path.join(KLASOR, dosya), "wb") as f:
        f.write(jpeg)

    kayit = {"id": no, "tarih": bugun.isoformat(), "kategori": kat_tr, "durum": "beklemede",
             "isim": konsept["isim"], "stil": konsept["stil"], "malzeme": konsept["malzeme"],
             "renk": konsept["renk"], "aciklama": konsept["aciklama"],
             "hashtagler": konsept["hashtagler"], "gorsel_prompt": konsept["gorsel_prompt"],
             "gorsel_dosya": dosya, "ilham": ilham,
             "gorsel_url": f"https://raw.githubusercontent.com/{REPO}/main/{dosya}"}
    tasarimlar.append(kayit)
    yaz(TASARIMLAR, tasarimlar)

    metin = (f"{kayit['isim']}  ({kat_tr})\n\n{kayit['aciklama']}\n\n{' '.join(kayit['hashtagler'])}\n\n"
             "Bu gorsel yapay zeka ile olusturulmustur.\n\n"
             "Paylasmak icin 'onay', vazgecmek icin 'ret' yaz.")
    tg("sendPhoto", data={"chat_id": chat_id_bul(), "caption": metin[:1000]},
       files={"photo": ("tasarim.jpg", jpeg, "image/jpeg")})
    log("uret", f"Tasarim #{no} uretildi ve onaya gonderildi: {kayit['isim']}")


def instagram_paylas(t):
    if not (IG_USER and IG_TOKEN):
        return None, "Instagram henuz bagli degil (IG_USER_ID / IG_ACCESS_TOKEN yok)"
    aciklama = (f"{t['isim']}\n\n{t['aciklama']}\n\n{' '.join(t['hashtagler'])}\n\n"
                "Bu gorsel yapay zeka ile olusturulmustur.")
    base = "https://graph.facebook.com/v21.0"
    r = requests.post(f"{base}/{IG_USER}/media", timeout=60,
                      data={"image_url": t["gorsel_url"], "caption": aciklama, "access_token": IG_TOKEN})
    if r.status_code != 200:
        return None, f"Medya olusturma hatasi: {r.text[:300]}"
    kap = r.json()["id"]
    for _ in range(12):  # Instagram gorseli isleyene kadar bekle
        d = requests.get(f"{base}/{kap}", params={"fields": "status_code", "access_token": IG_TOKEN}, timeout=30).json()
        if d.get("status_code") == "FINISHED":
            break
        time.sleep(5)
    r = requests.post(f"{base}/{IG_USER}/media_publish", timeout=60,
                      data={"creation_id": kap, "access_token": IG_TOKEN})
    if r.status_code != 200:
        return None, f"Yayinlama hatasi: {r.text[:300]}"
    return r.json()["id"], None


def kontrol():
    durum = oku(DURUM, {"offset": 0})
    chat = chat_id_bul()
    guncellemeler = tg("getUpdates", data={"offset": durum["offset"], "timeout": 0})["result"]
    tasarimlar = oku(TASARIMLAR, [])
    for u in guncellemeler:
        durum["offset"] = u["update_id"] + 1
        m = u.get("message")
        if not m or str(m["chat"]["id"]) != str(chat):
            continue
        yazi = (m.get("text") or "").strip().lower()
        bekleyen = [t for t in tasarimlar if t["durum"] == "beklemede"]
        if yazi in ("onay", "evet", "ok", "onayla"):
            if not bekleyen:
                mesaj_gonder("Onay bekleyen tasarim yok.")
                continue
            t = bekleyen[-1]
            t["durum"] = "onaylandi"
            post_id, hata = instagram_paylas(t)
            if post_id:
                t["durum"] = "yayinlandi"
                t["instagram_id"] = post_id
                t["yayin_zamani"] = datetime.datetime.utcnow().isoformat() + "Z"
                mesaj_gonder(f"Yayinlandi: {t['isim']}")
                log("paylas", f"#{t['id']} yayinlandi, id={post_id}")
            elif hata and "bagli degil" in hata:
                mesaj_gonder(f"'{t['isim']}' onaylandi ve kaydedildi. {hata}. Instagram'i baglayinca paylasilacak.")
                log("paylas", hata)
            else:
                t["durum"] = "hata"
                t["hata"] = hata
                mesaj_gonder(f"Paylasim basarisiz: {hata}")
                log("paylas", hata, hata=True)
        elif yazi in ("ret", "hayir", "hayır", "iptal"):
            if bekleyen:
                bekleyen[-1]["durum"] = "reddedildi"
                mesaj_gonder(f"'{bekleyen[-1]['isim']}' reddedildi. Yarin yeni bir tasarim gelecek.")
                log("onay", f"#{bekleyen[-1]['id']} reddedildi")
    yaz(TASARIMLAR, tasarimlar)
    yaz(DURUM, durum)


if __name__ == "__main__":
    komut = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if komut == "uret":
            uret()
        elif komut == "kontrol":
            kontrol()
        else:
            print(__doc__)
            sys.exit(1)
    except Exception as e:  # noqa
        log(komut or "genel", e, hata=True)
        try:
            if TG_TOKEN:
                mesaj_gonder(f"Otomasyon hatasi ({komut}): {temizle(e)[:300]}")
        except Exception:
            pass
        sys.exit(1)
