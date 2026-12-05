"""
routers/magazalar.py — Mağaza takibi API endpoint'leri

GET    /api/magazalar                         → takip edilen mağazalar listesi (istatistiklerle)
POST   /api/magazalar/ara                     → alan/keyword veya tek mağaza adına göre Etsy'de ara
GET    /api/magazalar/etsy/{shop_id}/listinglar → mağazanın aktif ürünlerini önizle (takipsiz de çalışır)
POST   /api/magazalar/ekle                    → mağazayı takibe al ve ürünlerini kaydet
DELETE /api/magazalar/{magaza_id}             → takibi bırak
GET    /api/magazalar/{magaza_id}/listinglar  → mağazanın DB'deki ürünleri
PATCH  /api/magaza-listingleri/{listing_id}   → tekil ürün takip_aktif toggle
"""
import asyncio
import logging
import time
import uuid
from datetime import date
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from supabase import Client

from config import ayarlar
from database import supabase_al

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/magazalar", tags=["magazalar"])
listing_router = APIRouter(prefix="/api/magaza-listingleri", tags=["magazalar"])

# Kısa ömürlü alan arama oturumları (TTL: 15 dakika)
_arama_oturumlari: dict[str, dict] = {}
_OTURUM_TTL_SN = 900


def _eski_oturumlari_temizle() -> None:
    simdi = time.monotonic()
    silinecek = [
        k for k, v in _arama_oturumlari.items()
        if simdi - v.get("olusturuldu", simdi) > _OTURUM_TTL_SN
    ]
    for k in silinecek:
        _arama_oturumlari.pop(k, None)
    if len(_arama_oturumlari) > 50:
        en_eski = sorted(_arama_oturumlari, key=lambda k: _arama_oturumlari[k].get("olusturuldu", 0))[: len(_arama_oturumlari) - 50]
        for k in en_eski:
            _arama_oturumlari.pop(k, None)


# ─── Yardımcı: Etsy API ─────────────────────────────────────────────────────

def _etsy_headers() -> dict:
    if not ayarlar.etsy_api_key:
        raise HTTPException(status_code=503, detail="Etsy API anahtarı yapılandırılmamış")
    return {"x-api-key": ayarlar.etsy_api_key}


async def _etsy_get(
    url: str,
    params: Optional[dict] = None,
    client: Optional[httpx.AsyncClient] = None,
) -> dict:
    """Etsy API'ye GET isteği atar (429 rate-limit durumunda kısa bekleyip 1 kez tekrar dener)."""
    headers = _etsy_headers()

    async def _do(c: httpx.AsyncClient) -> dict:
        r = await c.get(url, headers=headers, params=params or {})
        if r.status_code == 429:
            await asyncio.sleep(0.75)
            r = await c.get(url, headers=headers, params=params or {})
        r.raise_for_status()
        return r.json()

    if client is not None:
        return await _do(client)

    async with httpx.AsyncClient(timeout=20.0) as c:
        return await _do(c)


def _fiyat_hesapla(item: dict) -> tuple[Optional[float], str]:
    p = item.get("price") or {}
    divisor = p.get("divisor")
    fiyat = round(p.get("amount", 0) / divisor, 2) if divisor else None
    para_birimi = p.get("currency_code", "USD")
    return fiyat, para_birimi


def _etsy_listing_formatla(item: dict) -> dict:
    fiyat, para_birimi = _fiyat_hesapla(item)
    return {
        "etsy_listing_id": item["listing_id"],
        "baslik": (item.get("title") or "")[:500],
        "fiyat": fiyat,
        "para_birimi": para_birimi,
        "listing_type": item.get("listing_type"),
        "etiketler": item.get("tags") or [],
        "favori_sayisi": item.get("num_favorers", 0),
        "goruntuleme": item.get("views", 0),
        "stok_miktari": item.get("quantity", 0),
        "listing_url": item.get("url") or f"https://www.etsy.com/listing/{item['listing_id']}",
    }


def _yorum_puani_al(bilgi: dict) -> float:
    puan = bilgi.get("review_average")
    if puan is None:
        puan = bilgi.get("review_average_rating")
    return round(float(puan), 2) if puan else 0.0


# ─── Pydantic şemaları ──────────────────────────────────────────────────────

class MagazaEkleIstegi(BaseModel):
    shop_name: Optional[str] = None
    shop_id: Optional[int] = None
    arama_alani: Optional[str] = None
    haric_etsy_ids: list[int] = Field(default_factory=list)


class ListingTakipGuncelle(BaseModel):
    takip_aktif: bool


# ─── Etsy veri çekiciler ────────────────────────────────────────────────────

async def _magaza_bilgi_cek(
    shop_id: int,
    client: Optional[httpx.AsyncClient] = None,
) -> dict:
    try:
        return await _etsy_get(
            f"https://openapi.etsy.com/v3/application/shops/{shop_id}",
            client=client,
        )
    except Exception as e:
        logger.warning(f"Mağaza {shop_id} bilgisi çekilemedi: {e}")
        return {}


async def _magaza_listingleri_cek(
    shop_id: int,
    limit: int = 50,
    client: Optional[httpx.AsyncClient] = None,
) -> list[dict]:
    try:
        data = await _etsy_get(
            f"https://openapi.etsy.com/v3/application/shops/{shop_id}/listings/active",
            params={"limit": limit},
            client=client,
        )
        return data.get("results", [])
    except Exception as e:
        logger.warning(f"Mağaza {shop_id} listingleri çekilemedi: {e}")
        return []


async def _gunluk_listing_snapshotlarini_kaydet(
    sb: Client,
    kaydedilen_listinglar: list[dict],
    bugun: str,
) -> None:
    """
    Takip edilen her ürün için günlük stok/favori snapshot'ı kaydeder ve
    bir önceki güne göre günlük satış (stok düşüşü) deltasını hesaplar.
    Restock (stok artışı) durumunda eksi satış yazılmaz (0 kabul edilir).
    """
    takip_edilenler = [
        r for r in kaydedilen_listinglar
        if r.get("takip_aktif", True) and r.get("id")
    ]
    if not takip_edilenler:
        return

    listing_ids = [r["id"] for r in takip_edilenler]
    try:
        onceki_rows = (
            sb.table("magaza_listing_anliklari")
            .select("listing_id, tarih, stok_miktari, favori_sayisi")
            .in_("listing_id", listing_ids)
            .lt("tarih", bugun)
            .order("tarih", desc=True)
            .execute()
        ).data or []

        onceki_map: dict[str, dict] = {}
        for row in onceki_rows:
            lid = row["listing_id"]
            if lid not in onceki_map:
                onceki_map[lid] = row

        anlik_kayitlar = []
        for r in takip_edilenler:
            lid = r["id"]
            bugun_stok = r.get("stok_miktari") or 0
            bugun_fav = r.get("favori_sayisi") or 0
            onceki = onceki_map.get(lid)

            if onceki is not None:
                onceki_stok = onceki.get("stok_miktari") or 0
                onceki_fav = onceki.get("favori_sayisi") or 0
                gunluk_satis = max(0, onceki_stok - bugun_stok)
                gunluk_fav_degisim = max(0, bugun_fav - onceki_fav)
            else:
                gunluk_satis = 0
                gunluk_fav_degisim = 0

            anlik_kayitlar.append({
                "listing_id": lid,
                "tarih": bugun,
                "stok_miktari": bugun_stok,
                "favori_sayisi": bugun_fav,
                "goruntuleme": r.get("goruntuleme") or 0,
                "fiyat": r.get("fiyat"),
                "gunluk_satis": gunluk_satis,
                "gunluk_favori_degisim": gunluk_fav_degisim,
            })

        if anlik_kayitlar:
            sb.table("magaza_listing_anliklari").upsert(
                anlik_kayitlar,
                on_conflict="listing_id,tarih",
            ).execute()
    except Exception as e:
        logger.warning(f"Ürün günlük snapshot kaydı atlandı: {e}")


def _listinglere_gunluk_gecmis_ekle(
    sb: Client,
    listings: list[dict],
    gun_sayisi: int = 7,
) -> list[dict]:
    """Ürün listesine günlük satış özeti ve son N günün geçmişini tek sorguda ekler."""
    if not listings:
        return []

    listing_ids = [u["id"] for u in listings if u.get("id")]
    if not listing_ids:
        return listings

    gecmis_map: dict[str, list[dict]] = {}
    try:
        # PostgREST'in varsayılan 1000 satır limitine takılmamak için 100'erli parçalar halinde çek
        for i in range(0, len(listing_ids), 100):
            parca_ids = listing_ids[i : i + 100]
            rows = (
                sb.table("magaza_listing_anliklari")
                .select("listing_id, tarih, gunluk_satis, gunluk_favori_degisim, stok_miktari, goruntuleme")
                .in_("listing_id", parca_ids)
                .order("tarih", desc=True)
                .limit(len(parca_ids) * gun_sayisi)
                .execute()
            ).data or []
            for row in rows:
                lid = row["listing_id"]
                gecmis_map.setdefault(lid, []).append(row)
    except Exception as e:
        logger.warning(f"Ürün günlük geçmişi okunamadı: {e}")

    zengin = []
    for u in listings:
        hist = gecmis_map.get(u.get("id"), [])
        ilk_gun_mu = len(hist) < 2
        if hist and not ilk_gun_mu:
            bugun_satis = hist[0].get("gunluk_satis", 0)
            gunluk_fav_degisim = hist[0].get("gunluk_favori_degisim", 0)
            toplam_takip_satis = sum(h.get("gunluk_satis") or 0 for h in hist)
            bugun_goruntuleme = max(0, (hist[0].get("goruntuleme") or 0) - (hist[1].get("goruntuleme") or 0))
            donem_goruntuleme = max(0, (hist[0].get("goruntuleme") or 0) - (hist[-1].get("goruntuleme") or 0))
            donem_satis = sum((h.get("gunluk_satis") or 0) for h in hist[:-1])
            donem_gun_sayisi = len(hist) - 1
            donusum_orani = round((donem_satis / donem_goruntuleme) * 100, 1) if donem_goruntuleme > 0 else None
        else:
            bugun_satis = None
            gunluk_fav_degisim = 0
            toplam_takip_satis = 0
            bugun_goruntuleme = None
            donem_goruntuleme = None
            donem_gun_sayisi = 0
            donusum_orani = None

        zengin.append({
            **u,
            "ilk_gun_mu": ilk_gun_mu,
            "bugun_satis": bugun_satis,
            "gunluk_favori_degisim": gunluk_fav_degisim,
            "toplam_takip_satis": toplam_takip_satis,
            "bugun_goruntuleme": bugun_goruntuleme,
            "donem_goruntuleme": donem_goruntuleme,
            "donem_gun_sayisi": donem_gun_sayisi,
            "donusum_orani": donusum_orani,
            "gunluk_gecmis": [
                {
                    "tarih": h["tarih"],
                    "satis": h.get("gunluk_satis", 0),
                    "fav": h.get("gunluk_favori_degisim", 0),
                    "stok": h.get("stok_miktari", 0),
                }
                for h in hist[:gun_sayisi]
            ],
        })
    return zengin


async def magaza_urunlerini_senkronize_et(
    sb: Client,
    magaza_id: str,
    shop_id: int,
    haric_etsy_ids: Optional[list[int]] = None,
    mevcut_dislamalari_koru: bool = False,
    client: Optional[httpx.AsyncClient] = None,
) -> list[dict]:
    """
    Mağazanın aktif ürünlerini ve günlük istatistiğini Etsy'den çekip DB'ye kaydeder.
    - mevcut_dislamalari_koru=True ise kullanıcının daha önce takip_aktif=False yaptığı ürünler pasif kalır.
    - haric_etsy_ids verilirse o listing ID'ler takip_aktif=False olarak kaydedilir.
    """
    bilgi, listinglar = await asyncio.gather(
        _magaza_bilgi_cek(shop_id, client=client),
        _magaza_listingleri_cek(shop_id, limit=100, client=client),
    )

    haric_set: set[int] = set(haric_etsy_ids or [])
    if mevcut_dislamalari_koru:
        mevcut = (
            sb.table("magaza_listingleri")
            .select("etsy_listing_id, takip_aktif")
            .eq("magaza_id", magaza_id)
            .execute()
        )
        for row in mevcut.data or []:
            if row.get("takip_aktif") is False:
                haric_set.add(row["etsy_listing_id"])

    bugun = str(date.today())
    kaydedilen_listinglar: list[dict] = []

    if listinglar:
        kayitlar = []
        for item in listinglar:
            formatli = _etsy_listing_formatla(item)
            eid = formatli["etsy_listing_id"]
            kayitlar.append({
                "magaza_id": magaza_id,
                **formatli,
                "takip_aktif": eid not in haric_set,
                "son_guncellendi": bugun,
            })

        res = sb.table("magaza_listingleri").upsert(
            kayitlar,
            on_conflict="magaza_id,etsy_listing_id",
        ).execute()
        kaydedilen_listinglar = res.data or kayitlar
        logger.info(f"Mağaza {shop_id}: {len(kayitlar)} listing senkronize edildi")
        await _gunluk_listing_snapshotlarini_kaydet(sb, kaydedilen_listinglar, bugun)

    if bilgi:
        sb.table("magaza_anliklari").upsert(
            {
                "magaza_id": magaza_id,
                "tarih": bugun,
                "toplam_satis": bilgi.get("transaction_sold_count"),
                "yorum_sayisi": bilgi.get("review_count"),
                "yorum_puani": _yorum_puani_al(bilgi) or None,
                "aktif_listing_sayisi": len(listinglar),
            },
            on_conflict="magaza_id,tarih",
        ).execute()

    return kaydedilen_listinglar


# ─── Endpoint'ler ───────────────────────────────────────────────────────────

@router.get("")
async def magazalari_listele(sb: Client = Depends(supabase_al)):
    """Takip edilen mağazaları takip edilen ürün sayısı ve son satış istatistikleriyle döner."""
    r = (
        sb.table("magazalar")
        .select("*")
        .eq("takip_aktif", True)
        .order("guncellendi", desc=True)
        .execute()
    )
    magazalar = r.data or []
    if not magazalar:
        return []

    magaza_ids = [m["id"] for m in magazalar]

    # 2 toplu sorgu ile tüm mağazaların ürün sayısını ve son snapshot'ını al (N+1 yok)
    listing_rows = (
        sb.table("magaza_listingleri")
        .select("magaza_id, takip_aktif")
        .in_("magaza_id", magaza_ids)
        .execute()
    ).data or []

    anlik_rows = (
        sb.table("magaza_anliklari")
        .select("magaza_id, tarih, toplam_satis, yorum_sayisi, yorum_puani")
        .in_("magaza_id", magaza_ids)
        .order("tarih", desc=True)
        .execute()
    ).data or []

    takip_sayaci: dict[str, int] = {}
    toplam_sayaci: dict[str, int] = {}
    for row in listing_rows:
        mid = row["magaza_id"]
        toplam_sayaci[mid] = toplam_sayaci.get(mid, 0) + 1
        if row.get("takip_aktif", True):
            takip_sayaci[mid] = takip_sayaci.get(mid, 0) + 1

    son_anlik: dict[str, dict] = {}
    onceki_anlik: dict[str, dict] = {}
    for row in anlik_rows:
        mid = row["magaza_id"]
        if mid not in son_anlik:
            son_anlik[mid] = row
        elif mid not in onceki_anlik:
            onceki_anlik[mid] = row

    sonuc = []
    for m in magazalar:
        mid = m["id"]
        anlik = son_anlik.get(mid, {})
        onceki = onceki_anlik.get(mid, {})
        gunluk_satis_artis = None
        if anlik.get("toplam_satis") is not None and onceki.get("toplam_satis") is not None:
            gunluk_satis_artis = max(0, anlik["toplam_satis"] - onceki["toplam_satis"])
        sonuc.append({
            **m,
            "takip_edilen_urun_sayisi": takip_sayaci.get(mid, 0),
            "toplam_urun_sayisi": toplam_sayaci.get(mid, 0),
            "toplam_satis": anlik.get("toplam_satis"),
            "gunluk_satis_artis": gunluk_satis_artis,
            "yorum_puani": anlik.get("yorum_puani"),
            "yorum_sayisi": anlik.get("yorum_sayisi"),
        })
    return sonuc


@router.post("/ara")
async def magaza_ara(
    keyword: str,
    tur: str = "alan",
    sb: Client = Depends(supabase_al),
):
    """
    Etsy'de arama yapar:
    - tur=alan   : keyword alanında en çok satan mağazaları bulur
    - tur=magaza : doğrudan mağaza adına göre arar
    """
    temiz_kw = keyword.strip()
    if not temiz_kw:
        raise HTTPException(status_code=400, detail="Arama metni boş olamaz")

    if tur == "magaza":
        return await _tek_magaza_ara(temiz_kw, sb)
    return await _alan_magaza_ara(temiz_kw, sb)


def _takip_haritasi_al(sb: Client, shop_ids: list[int]) -> dict[int, str]:
    """Verilen shop_id'lerden aktif takip edilenlerin {shop_id: magaza_id} haritasını döner."""
    if not shop_ids:
        return {}
    try:
        r = (
            sb.table("magazalar")
            .select("id, shop_id")
            .in_("shop_id", shop_ids)
            .eq("takip_aktif", True)
            .execute()
        )
        return {row["shop_id"]: row["id"] for row in (r.data or [])}
    except Exception:
        return {}


def _magaza_karti_olustur(
    shop_id: int,
    bilgi: dict,
    sonuc_sayisi: Optional[int],
    takip_map: dict[int, str],
) -> dict:
    magaza_id = takip_map.get(shop_id)
    sname = bilgi.get("shop_name", f"Shop #{shop_id}")
    kart = {
        "shop_id": shop_id,
        "shop_name": sname,
        "toplam_satis": bilgi.get("transaction_sold_count", 0),
        "yorum_sayisi": bilgi.get("review_count", 0),
        "yorum_puani": _yorum_puani_al(bilgi),
        "url": bilgi.get("url") or f"https://www.etsy.com/shop/{sname}",
        "takip_ediliyor": magaza_id is not None,
        "magaza_id": magaza_id,
    }
    if sonuc_sayisi is not None:
        kart["sonuc_sayisi"] = sonuc_sayisi
    return kart


async def _alan_urunlerinden_magaza_haritasi(
    keyword: str,
    max_magaza: int = 100,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[list[int], dict[int, int]]:
    """
    Keyword için Etsy'den en fazla 2 sayfa (200 ilan) çekip benzersiz shop_id haritası çıkarır.
    """
    sayfa1 = await _etsy_get(
        "https://openapi.etsy.com/v3/application/listings/active",
        params={"keywords": keyword, "limit": 100, "offset": 0, "sort_on": "score"},
        client=client,
    )
    tum_sonuclar = list(sayfa1.get("results", []))

    shop_map: dict[int, int] = {}
    for item in tum_sonuclar:
        sid = item.get("shop_id")
        if sid:
            shop_map[sid] = shop_map.get(sid, 0) + 1

    # 100 mağazaya ulaşmak için gerekirse 2. sayfayı da (100..200) çek
    if len(tum_sonuclar) == 100 and len(shop_map) < max_magaza:
        await asyncio.sleep(0.25)
        sayfa2 = await _etsy_get(
            "https://openapi.etsy.com/v3/application/listings/active",
            params={"keywords": keyword, "limit": 100, "offset": 100, "sort_on": "score"},
            client=client,
        )
        for item in sayfa2.get("results", []):
            sid = item.get("shop_id")
            if sid:
                shop_map[sid] = shop_map.get(sid, 0) + 1

    top_shop_ids = sorted(shop_map, key=shop_map.__getitem__, reverse=True)[:max_magaza]
    return top_shop_ids, shop_map


async def _arka_plan_magaza_tara(
    arama_id: str,
    top_shop_ids: list[int],
    shop_map: dict[int, int],
    sb: Client,
) -> None:
    """100'e kadar mağazayı 4 istek/sn hızında tarayıp toplam satışa göre sıralar."""
    oturum = _arama_oturumlari.get(arama_id)
    if not oturum:
        return

    try:
        shop_infos: list[tuple[int, dict]] = []
        async with httpx.AsyncClient(timeout=20.0) as client:
            for idx in range(0, len(top_shop_ids), 4):
                grup = top_shop_ids[idx : idx + 4]
                if idx > 0:
                    await asyncio.sleep(1.0)
                sonuclar = await asyncio.gather(
                    *(_magaza_bilgi_cek(sid, client=client) for sid in grup)
                )
                for sid, bilgi in zip(grup, sonuclar):
                    shop_infos.append((sid, bilgi))
                oturum["taranan"] = len(shop_infos)

        takip_map = _takip_haritasi_al(sb, top_shop_ids)
        magazalar = [
            _magaza_karti_olustur(sid, bilgi, shop_map.get(sid, 0), takip_map)
            for sid, bilgi in shop_infos
            if bilgi
        ]
        magazalar.sort(key=lambda x: x["toplam_satis"], reverse=True)
        oturum["sonuclar"] = magazalar
        oturum["durum"] = "tamamlandi"
    except Exception as e:
        logger.error(f"Arka plan mağaza tarama hatası ({arama_id}): {e}")
        oturum["durum"] = "hata"
        oturum["hata"] = str(e)


@router.post("/ara/baslat")
async def magaza_ara_baslat(
    keyword: str,
    hedef_magaza: int = Query(100, ge=1, le=100),
    sb: Client = Depends(supabase_al),
):
    """
    Alan aramasını arka planda başlatır (100 mağazaya kadar).
    Frontend /ara-durum/{arama_id} ile ilerlemeyi ve 20'şerli sayfaları çeker.
    """
    temiz_kw = keyword.strip()
    if not temiz_kw:
        raise HTTPException(status_code=400, detail="Arama metni boş olamaz")

    _etsy_headers()
    _eski_oturumlari_temizle()

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            top_shop_ids, shop_map = await _alan_urunlerinden_magaza_haritasi(
                temiz_kw, max_magaza=hedef_magaza, client=client
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Alan araması başlatma hatası '{temiz_kw}': {e}")
        raise HTTPException(status_code=500, detail=str(e))

    arama_id = str(uuid.uuid4())
    oturum = {
        "arama_id": arama_id,
        "keyword": temiz_kw,
        "durum": "tamamlandi" if not top_shop_ids else "devam_ediyor",
        "taranan": 0,
        "toplam_hedef": len(top_shop_ids),
        "sonuclar": [],
        "hata": None,
        "olusturuldu": time.monotonic(),
    }
    _arama_oturumlari[arama_id] = oturum

    if top_shop_ids:
        oturum["_task"] = asyncio.create_task(
            _arka_plan_magaza_tara(arama_id, top_shop_ids, shop_map, sb)
        )

    return {
        "arama_id": arama_id,
        "durum": oturum["durum"],
        "toplam_hedef": oturum["toplam_hedef"],
    }


@router.get("/ara-durum/{arama_id}")
async def magaza_ara_durum(
    arama_id: str,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    sb: Client = Depends(supabase_al),
):
    """Arka plan alan aramasının ilerlemesini ve tamamlandıysa satışa göre sıralı sayfasını döner."""
    oturum = _arama_oturumlari.get(arama_id)
    if not oturum:
        raise HTTPException(status_code=404, detail="Arama oturumu bulunamadı veya süresi doldu")

    tum = oturum["sonuclar"]
    sayfa: list[dict] = []
    if oturum["durum"] == "tamamlandi" and tum:
        ham_sayfa = tum[offset : offset + limit]
        if ham_sayfa:
            takip_map = _takip_haritasi_al(sb, [m["shop_id"] for m in ham_sayfa])
            sayfa = [
                {
                    **m,
                    "takip_ediliyor": m["shop_id"] in takip_map,
                    "magaza_id": takip_map.get(m["shop_id"]),
                }
                for m in ham_sayfa
            ]

    return {
        "arama_id": arama_id,
        "durum": oturum["durum"],
        "taranan": oturum["taranan"],
        "toplam_hedef": oturum["toplam_hedef"],
        "toplam_sonuc": len(tum),
        "offset": offset,
        "limit": limit,
        "sonuclar": sayfa,
        "hata": oturum.get("hata"),
    }


async def _tek_magaza_ara(shop_name: str, sb: Client) -> list[dict]:
    """Mağaza adına göre Etsy'de mağaza arar."""
    try:
        data = await _etsy_get(
            "https://openapi.etsy.com/v3/application/shops",
            params={"shop_name": shop_name},
        )
        results = data.get("results", [])
        takip_map = _takip_haritasi_al(sb, [s["shop_id"] for s in results if s.get("shop_id")])
        return [_magaza_karti_olustur(s["shop_id"], s, None, takip_map) for s in results]
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Mağaza arama hatası: {e}")
        raise HTTPException(status_code=500, detail=str(e))


async def _alan_magaza_ara(keyword: str, sb: Client) -> list[dict]:
    """
    Keyword alanındaki en iyi mağazaları bulur.
    Etsy 5 req/sn limitine uyarak mağaza bilgisi çeker.
    """
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            top_shop_ids, shop_map = await _alan_urunlerinden_magaza_haritasi(
                keyword, max_magaza=12, client=client
            )
            if not top_shop_ids:
                return []

            async def fetch_one(idx: int, sid: int) -> tuple[int, dict]:
                if idx > 0:
                    await asyncio.sleep(idx * 0.25)
                return sid, await _magaza_bilgi_cek(sid, client=client)

            shop_infos = await asyncio.gather(
                *(fetch_one(idx, sid) for idx, sid in enumerate(top_shop_ids))
            )

        takip_map = _takip_haritasi_al(sb, top_shop_ids)
        magazalar = [
            _magaza_karti_olustur(shop_id, bilgi, shop_map[shop_id], takip_map)
            for shop_id, bilgi in shop_infos
            if bilgi
        ]
        magazalar.sort(key=lambda x: x["toplam_satis"], reverse=True)
        return magazalar

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Alan arama hatası '{keyword}': {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/etsy/{shop_id}/listinglar")
async def etsy_magaza_listing_onizleme(
    shop_id: int,
    sb: Client = Depends(supabase_al),
):
    """
    Mağaza takip edilsin ya da edilmesin ürünlerini listeler.
    Takip ediliyorsa ve DB'de ürünleri varsa DB'den; yoksa Etsy'den anlık çeker.
    """
    try:
        mevcut = (
            sb.table("magazalar")
            .select("id")
            .eq("shop_id", shop_id)
            .eq("takip_aktif", True)
            .execute()
        )
        if mevcut.data:
            magaza_id = mevcut.data[0]["id"]
            db_urunler = (
                sb.table("magaza_listingleri")
                .select("*")
                .eq("magaza_id", magaza_id)
                .order("favori_sayisi", desc=True)
                .execute()
            ).data or []
            if db_urunler:
                zengin_urunler = _listinglere_gunluk_gecmis_ekle(sb, db_urunler)
                return [{**u, "kayitli": True} for u in zengin_urunler]
    except Exception as e:
        logger.warning(f"Mağaza önizleme DB kontrolü atlandı ({shop_id}): {e}")

    # DB'de henüz yoksa Etsy'den canlı çek
    raw_results = await _magaza_listingleri_cek(shop_id, limit=50)
    urunler = [
        {
            **_etsy_listing_formatla(item),
            "id": None,
            "takip_aktif": False,
            "kayitli": False,
        }
        for item in raw_results
    ]
    urunler.sort(key=lambda x: x["favori_sayisi"], reverse=True)
    return urunler


@router.post("/ekle")
async def magaza_ekle(
    istek: MagazaEkleIstegi,
    sb: Client = Depends(supabase_al),
):
    """
    Mağazayı takibe alır, tüm ürünlerini senkron şekilde kaydeder ve ürünleri döner.
    Böylece kullanıcı hemen ardından ürünlerden istediğini tikten çıkarabilir.
    """
    if not istek.shop_id and not istek.shop_name:
        raise HTTPException(status_code=400, detail="shop_name veya shop_id gerekli")

    shop_id = istek.shop_id
    shop_name = istek.shop_name

    if not shop_id and shop_name:
        try:
            data = await _etsy_get(
                "https://openapi.etsy.com/v3/application/shops",
                params={"shop_name": shop_name},
            )
            results = data.get("results", [])
            if not results:
                raise HTTPException(status_code=404, detail=f"'{shop_name}' mağazası bulunamadı")
            shop_id = results[0]["shop_id"]
            shop_name = results[0]["shop_name"]
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    mevcut = sb.table("magazalar").select("id, shop_name").eq("shop_id", shop_id).execute()
    if mevcut.data:
        magaza_id = mevcut.data[0]["id"]
        shop_name = shop_name or mevcut.data[0].get("shop_name")
        sb.table("magazalar").update({
            "takip_aktif": True,
            "arama_alani": istek.arama_alani,
        }).eq("shop_id", shop_id).execute()
    else:
        yeni = sb.table("magazalar").insert({
            "shop_id": shop_id,
            "shop_name": shop_name or f"Shop #{shop_id}",
            "arama_alani": istek.arama_alani,
            "takip_aktif": True,
        }).execute()
        magaza_id = yeni.data[0]["id"]

    # Tüm ürünleri senkron olarak çek ve kaydet (kullanıcıya hemen dönebilmek için)
    kaydedilen_listinglar = await magaza_urunlerini_senkronize_et(
        sb=sb,
        magaza_id=magaza_id,
        shop_id=shop_id,
        haric_etsy_ids=istek.haric_etsy_ids,
        mevcut_dislamalari_koru=False,
    )
    zengin_listinglar = _listinglere_gunluk_gecmis_ekle(sb, kaydedilen_listinglar)

    return {
        "basarili": True,
        "magaza_id": magaza_id,
        "shop_id": shop_id,
        "shop_name": shop_name,
        "listinglar": [{**u, "kayitli": True} for u in zengin_listinglar],
    }


@router.delete("/{magaza_id}")
async def magaza_takibi_birak(
    magaza_id: str,
    sb: Client = Depends(supabase_al),
):
    """Mağazayı takipten çıkarır (soft delete — geçmiş verileri silmez)."""
    r = (
        sb.table("magazalar")
        .update({"takip_aktif": False})
        .eq("id", magaza_id)
        .execute()
    )
    if not r.data:
        raise HTTPException(status_code=404, detail="Mağaza bulunamadı")
    return {"basarili": True}


@router.get("/{magaza_id}/listinglar")
async def magaza_listingleri_getir(
    magaza_id: str,
    sadece_takip: bool = False,
    sb: Client = Depends(supabase_al),
):
    """Mağazanın DB'deki ürünlerini günlük satış geçmişiyle birlikte döner."""
    q = (
        sb.table("magaza_listingleri")
        .select("*")
        .eq("magaza_id", magaza_id)
        .order("favori_sayisi", desc=True)
    )
    if sadece_takip:
        q = q.eq("takip_aktif", True)
    r = q.execute()
    urunler = r.data or []
    zengin = _listinglere_gunluk_gecmis_ekle(sb, urunler)
    return [{**u, "kayitli": True} for u in zengin]


@listing_router.patch("/{listing_id}")
async def listing_takip_guncelle(
    listing_id: str,
    istek: ListingTakipGuncelle,
    sb: Client = Depends(supabase_al),
):
    """Tekil ürün takibini açar/kapatır."""
    r = (
        sb.table("magaza_listingleri")
        .update({"takip_aktif": istek.takip_aktif})
        .eq("id", listing_id)
        .execute()
    )
    if not r.data:
        raise HTTPException(status_code=404, detail="Listing bulunamadı")
    return {"basarili": True}
