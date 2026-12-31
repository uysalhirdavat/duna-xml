import requests
import re
import json
import html
import time
import os
import math
import tempfile
from pathlib import Path
from decimal import Decimal, InvalidOperation

from collections import Counter
from urllib.parse import quote, urljoin, urlparse
from bs4 import BeautifulSoup
from lxml import etree


BASE_URL = "https://www.duna.com.tr"
CATALOG_URL = BASE_URL + "/all-products"

FALLBACK_CATEGORY_URLS = [
    BASE_URL + "/boya-tabancasi"
]

MAX_PAGE = 250
# Kalibrasyon: 16.12.2026'da /all-products'tan eksiksiz okunan 1744 ürün.
# Gerçek ürün kaldırmalarına %5 tolerans; daha büyük düşüş elle incelenir.
CATALOG_RETENTION = 0.95
MIN_CATALOG_PRODUCTS = 1657
BASELINE_PATH = Path(__file__).resolve().parent / "catalog_baseline.json"
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
RETRY_DELAYS = (3, 10, 30)
HTTP_FAILURE_STREAK = 0



HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/152.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "tr-TR,tr;q=0.9,en;q=0.8",
}


session = requests.Session()
session.headers.update(HEADERS)


# =========================================================
# GENEL
# =========================================================

def temizle(value):
    if value is None:
        return ""
    return str(value).strip()


def tl_fiyat_cevir(value):
    """
    1.434,64 -> 1434.64
    789,05   -> 789.05
    789.05   -> 789.05
    """

    if value is None:
        return ""

    value = str(value).strip()
    value = re.sub(r"[^0-9,.\-]", "", value)

    if not value:
        return ""

    if "," in value and "." in value:

        if value.rfind(",") > value.rfind("."):
            value = value.replace(".", "").replace(",", ".")
        else:
            value = value.replace(",", "")

    elif "," in value:

        value = value.replace(".", "").replace(",", ".")

    else:

        if re.fullmatch(r"-?\d{1,3}(?:\.\d{3})+", value):
            value = value.replace(".", "")

    try:
        price = float(value)

        if price <= 0:
            return ""

        return f"{price:.2f}"

    except Exception:
        return ""


# =========================================================
# DUNA BAYİ GİRİŞİ
# =========================================================

def tsoft_turkce_aktif_et():
    """
    Duna'nın kullandığı T-Soft dil mekanizmasını doğrudan kullanır.
    Site üzerindeki dil seçici de aynı servis ailesini kullanır.
    """

    # 1) Dil + para birimi yönlendirmesi
    redirect_url = (
        BASE_URL
        + "/srv/service/language/redirect/tr/TL"
    )

    try:
        response = session.get(
            redirect_url,
            headers={
                "Referer": BASE_URL + "/",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=30,
            allow_redirects=True,
        )
        response.raise_for_status()
    except Exception as exc:
        print(
            "UYARI: T-Soft dil yonlendirmesi basarisiz:",
            exc
        )

    # 2) Aktif dili kontrol et
    try:
        check = session.get(
            BASE_URL
            + "/srv/service/language/get-language/",
            headers={
                "Referer": BASE_URL + "/",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=30,
            allow_redirects=True,
        )
        check.raise_for_status()

        text = temizle(
            check.text
        )

        print(
            "T-Soft aktif dil cevabi:",
            text[:200]
        )

    except Exception as exc:
        print(
            "UYARI: T-Soft aktif dil kontrolu basarisiz:",
            exc
        )


def tsoft_urun_turkce_url(
    product_id,
    product_url
):
    """
    Duna/T-Soft'un kendi ürün dil değiştirme servisini kullanır:
    /srv/service/language/change/tr/product/{ID}/

    Servisin döndürdüğü Türkçe URL bulunursa onu kullanır.
    URL bulunamazsa servis yine de oturum dilini TR yapmış olacağından
    mevcut ürün URL'si tekrar Türkçe oturumla açılır.
    """

    change_url = (
        BASE_URL
        + "/srv/service/language/change/tr/product/"
        + quote(
            str(product_id),
            safe=""
        )
        + "/"
    )

    try:
        response = session.get(
            change_url,
            headers={
                "Referer": product_url,
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=30,
            allow_redirects=True,
        )
        response.raise_for_status()

        # Redirect sonunda gerçek ürün URL'sine geldiysek kullan.
        if (
            response.url
            and "srv/service/language/" not in response.url
            and response.url.startswith(BASE_URL)
        ):
            return response.url

        # JSON içinden URL/redirect bulmayı dene.
        try:
            data = response.json()

            def url_ara(obj):
                if isinstance(obj, str):
                    value = obj.strip()

                    if value.startswith("http"):
                        return value

                    if value.startswith("/"):
                        return urljoin(
                            BASE_URL,
                            value
                        )

                if isinstance(obj, dict):
                    for key in [
                        "url",
                        "redirect",
                        "redirect_url",
                        "href",
                        "link",
                        "location"
                    ]:
                        if key in obj:
                            found = url_ara(
                                obj[key]
                            )

                            if found:
                                return found

                    for value in obj.values():
                        found = url_ara(
                            value
                        )

                        if found:
                            return found

                if isinstance(obj, list):
                    for value in obj:
                        found = url_ara(
                            value
                        )

                        if found:
                            return found

                return ""

            found_url = url_ara(
                data
            )

            if found_url:
                return found_url

        except Exception:
            pass

        # Düz metin içinde Duna ürün URL'si varsa kullan.
        match = re.search(
            r'https?://www\.duna\.com\.tr/[^\s"\'<>]+',
            response.text
        )

        if match:
            return html.unescape(
                match.group(0)
            )

    except Exception as exc:
        print(
            "UYARI: Urun Turkce dil servisi basarisiz |",
            product_id,
            "|",
            exc
        )

    return product_url


def duna_giris_yap():

    username = os.environ.get(
        "DUNA_USERNAME",
        ""
    ).strip()

    password = os.environ.get(
        "DUNA_PASSWORD",
        ""
    )

    if not username or not password:
        raise RuntimeError(
            "DUNA_USERNAME veya DUNA_PASSWORD GitHub Secret bulunamadi."
        )

    # Duna'yı en baştan T-Soft'un kendi Türkçe dil oturumuna geçir.
    tsoft_turkce_aktif_et()

    giris_sayfasi = (
        BASE_URL
        + "/bayi-girisi-sayfasi"
    )

    r = session.get(
        giris_sayfasi,
        params={
            "language": "tr"
        },
        timeout=30,
        allow_redirects=True
    )

    r.raise_for_status()

    login_url = (
        BASE_URL
        + "/srv/customer/signin/email/"
        + quote(
            username,
            safe=""
        )
        + "?language=tr"
    )

    response = session.post(
        login_url,
        data={
            "password": password,
            "remember": "1"
        },
        headers={
            "Referer": giris_sayfasi,
            "Origin": BASE_URL,
            "X-Requested-With": "XMLHttpRequest",
        },
        timeout=30,
        allow_redirects=True,
    )

    response.raise_for_status()

    # Girişten sonra dili tekrar TR'ye sabitle.
    tsoft_turkce_aktif_et()

    check = session.get(
        BASE_URL
        + "/uye-siparisleri",
        params={
            "language": "tr"
        },
        timeout=30,
        allow_redirects=True
    )

    check.raise_for_status()

    if (
        "uye-siparisleri"
        not in check.url.lower()
    ):
        raise RuntimeError(
            "Duna bayi girisi basarisiz."
        )

    print(
        "Duna bayi girisi basarili."
    )


# =========================================================
# HTTP
# =========================================================

def guvenli_get(url, *, headers=None, params=None, allow_404=False):
    """Salt okuma isteklerinde geçici ağ/sunucu hatalarını tekrar dene."""
    global HTTP_FAILURE_STREAK
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            response = session.get(
                url, headers=headers, params=params, timeout=(12, 45),
                allow_redirects=True,
            )
            if allow_404 and response.status_code == 404:
                HTTP_FAILURE_STREAK = 0
                return response
            response.raise_for_status()
            HTTP_FAILURE_STREAK = 0
            return response
        except (requests.Timeout, requests.ConnectionError, requests.HTTPError) as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if isinstance(exc, requests.HTTPError) and status not in RETRY_STATUS:
                HTTP_FAILURE_STREAK += 1
                raise
            if attempt == len(RETRY_DELAYS):
                HTTP_FAILURE_STREAK += 1
                raise
            delay = RETRY_DELAYS[attempt]
            if status == 429 and exc.response is not None:
                try:
                    delay = max(delay, min(60, int(exc.response.headers.get("Retry-After", "0"))))
                except ValueError:
                    pass
            print(f"Geçici HTTP hatası | status={status} | yeniden deneme={attempt+1} | bekleme={delay}s")
            time.sleep(delay)


def sayfa_getir(url, referer=None, params=None):
    headers = {"Referer": referer} if referer else None
    final_params = dict(params or {})
    final_params.setdefault("language", "tr")
    return guvenli_get(url, headers=headers, params=final_params).text


# =========================================================
# PRODUCT_DATA
# =========================================================

def product_data_bul(html_text):

    products = []

    pattern = re.compile(
        r"PRODUCT_DATA\.push\("
        r"JSON\.parse\('((?:\\.|[^'])*)'\)"
        r"\)",
        re.DOTALL
    )

    for match in pattern.finditer(html_text):

        raw = match.group(1)

        try:

            decoded = bytes(
                raw,
                "utf-8"
            ).decode(
                "unicode_escape"
            )

            decoded = decoded.encode(
                "latin1"
            ).decode(
                "utf-8"
            )

        except Exception:

            decoded = (
                raw
                .replace("\\'", "'")
                .replace('\\"', '"')
            )

        try:

            data = json.loads(decoded)
            products.append(data)

        except Exception:
            continue

    return products


# =========================================================
# SAYFA TÜRÜ
# =========================================================

def sayfa_kategori_mi(html_text):

    patterns = [
        r"PAGE_TYPE\s*=\s*['\"]category['\"]",
        r"PAGE_TYPE['\"]?\s*:\s*['\"]category['\"]",
        r"['\"]PAGE_TYPE['\"]\s*=\s*['\"]category['\"]",
    ]

    for pattern in patterns:

        if re.search(
            pattern,
            html_text,
            re.I
        ):
            return True

    return False


# =========================================================
# KATEGORİ KEŞFİ
# =========================================================

def kategori_adayi_mi(url):

    parsed = urlparse(url)

    if (
        parsed.netloc
        and parsed.netloc not in {
            "www.duna.com.tr",
            "duna.com.tr"
        }
    ):
        return False

    path = parsed.path.rstrip("/")

    if not path:
        return False

    yasakli = (
        "/srv/",
        "/resources/",
        "/uploads/",
        "/uye-",
        "/bayi-",
        "/sepet",
        "/favori",
        "/iletisim",
        "/hakkimizda",
        "/blog",
        "/marka",
        "/search",
        "/arama",
        "/siparis",
        "/odeme",
        "/customer",
        "/account",
        "/login",
        "/signin",
    )

    if any(x in path.lower() for x in yasakli):
        return False

    if path.lower().endswith(
        (
            ".jpg",
            ".jpeg",
            ".png",
            ".webp",
            ".gif",
            ".svg",
            ".pdf",
            ".css",
            ".js",
            ".xml",
            ".ico",
        )
    ):
        return False

    return True


def kategori_url_kesfet():

    print(
        "Kategori listesi kesfediliyor:",
        CATALOG_URL
    )

    try:

        katalog_html = sayfa_getir(
            CATALOG_URL
        )

    except Exception as exc:

        print(
            "Kategori kesfi basarisiz:",
            exc
        )

        return FALLBACK_CATEGORY_URLS[:]

    soup = BeautifulSoup(
        katalog_html,
        "html.parser"
    )

    counts = Counter()

    for a in soup.find_all(
        "a",
        href=True
    ):

        href = html.unescape(
            a.get("href", "")
        ).strip()

        if not href:
            continue

        if href.startswith(
            (
                "#",
                "javascript:",
                "mailto:",
                "tel:"
            )
        ):
            continue

        absolute = urljoin(
            BASE_URL + "/",
            href
        )

        parsed = urlparse(
            absolute
        )

        clean = (
            f"{parsed.scheme}://"
            f"{parsed.netloc}"
            f"{parsed.path}"
        ).rstrip("/")

        if kategori_adayi_mi(clean):
            counts[clean] += 1

    adaylar = [
        url
        for url, count in counts.items()
        if count >= 2
    ]

    if CATALOG_URL not in adaylar:
        adaylar.insert(
            0,
            CATALOG_URL
        )

    for url in FALLBACK_CATEGORY_URLS:

        if url not in adaylar:
            adaylar.append(url)

    print(
        "Ham kategori adayi:",
        len(adaylar)
    )

    kategoriler = []

    for i, url in enumerate(
        adaylar,
        1
    ):

        try:

            if url == CATALOG_URL:
                page_html = katalog_html
            else:
                page_html = sayfa_getir(url)

            products = product_data_bul(
                page_html
            )

            # ÜRÜN DETAY SAYFALARINI KATEGORİ SANMA.
            if (
                products
                and sayfa_kategori_mi(page_html)
            ):

                kategoriler.append(url)

                print(
                    f"Kategori bulundu "
                    f"({i}/{len(adaylar)}): "
                    f"{url} | "
                    f"urun={len(products)}"
                )

        except Exception as exc:

            print(
                "Kategori adayi okunamadi:",
                url,
                exc
            )

        time.sleep(0.03)

    kategoriler = list(
        dict.fromkeys(kategoriler)
    )

    if not kategoriler:

        print(
            "Kategori bulunamadi, fallback kullaniliyor."
        )

        return FALLBACK_CATEGORY_URLS[:]

    print(
        "Dogrulanan kategori sayisi:",
        len(kategoriler)
    )

    return kategoriler


# =========================================================
# KATEGORİ LINK
# =========================================================

def kategori_link_bul(category_url):

    parsed = urlparse(
        category_url
    )

    return (
        parsed.path
        .strip("/")
        .split("/")[-1]
    )


# =========================================================
# SAYFALAMA
# =========================================================

def ikinci_sayfa_getir(
    category_url,
    link,
    pg
):

    """
    Duna tarayıcı isteğinde gördüğümüz yapı:

    products?link=el-aletleri&pg=2&language=tr

    Önce T-Soft servisinin trailing-slash sürümü denenir.

    Çalışmazsa tarayıcı adres çubuğunda gördüğümüz
    kategori?ps=2 yöntemi denenir.
    """

    service_urls = [
        BASE_URL + "/srv/service/product/products/",
        BASE_URL + "/srv/service/product/products",
    ]

    for service_url in service_urls:

        try:

            response = session.get(
                service_url,
                params={
                    "link": link,
                    "pg": pg,
                    "language": "tr"
                },
                headers={
                    "Referer": category_url,
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=45,
                allow_redirects=True
            )

            print(
                f"Sayfa istegi | "
                f"pg={pg} | "
                f"status={response.status_code} | "
                f"url={response.url}"
            )

            if response.status_code != 200:
                continue

            products = product_data_bul(
                response.text
            )

            if products:

                print(
                    f"Servis basarili | "
                    f"pg={pg} | "
                    f"urun={len(products)}"
                )

                return (
                    response.text,
                    products
                )

        except Exception as exc:

            print(
                "Servis hatasi:",
                service_url,
                exc
            )

    # -----------------------------------------------------
    # YEDEK YÖNTEM
    # Tarayıcı adresinde:
    # /el-aletleri?ps=2
    # görmüştük.
    # -----------------------------------------------------

    try:

        response = session.get(
            category_url,
            params={
                "ps": pg
            },
            headers={
                "Referer": category_url
            },
            timeout=45,
            allow_redirects=True
        )

        print(
            f"PS yedek istegi | "
            f"pg={pg} | "
            f"status={response.status_code} | "
            f"url={response.url}"
        )

        if response.status_code == 200:

            products = product_data_bul(
                response.text
            )

            if products:

                return (
                    response.text,
                    products
                )

    except Exception as exc:

        print(
            "PS yedek hatasi:",
            category_url,
            exc
        )

    return "", []


def kategori_tum_sayfalar(
    category_url,
    first_html
):

    first_products = product_data_bul(
        first_html
    )

    sayfalar = [
        (
            1,
            first_html,
            first_products
        )
    ]

    if not first_products:
        return sayfalar

    link = kategori_link_bul(
        category_url
    )

    if not link:
        return sayfalar

    print(
        f"Sayfalama basliyor | "
        f"link={link} | "
        f"ilk_sayfa={len(first_products)}"
    )

    seen_page_ids = {
        temizle(p.get("id"))
        for p in first_products
        if temizle(p.get("id"))
    }

    for pg in range(
        2,
        MAX_PAGE + 1
    ):

        page_html, products = (
            ikinci_sayfa_getir(
                category_url,
                link,
                pg
            )
        )

        if not products:

            print(
                f"Sayfalama bitti | "
                f"{category_url} | "
                f"son_sayfa={pg - 1}"
            )

            break

        ids = {
            temizle(p.get("id"))
            for p in products
            if temizle(p.get("id"))
        }

        yeni_ids = (
            ids -
            seen_page_ids
        )

        if not yeni_ids:

            print(
                f"Sayfalama tekrar etti | "
                f"{category_url} | "
                f"pg={pg}"
            )

            break

        sayfalar.append(
            (
                pg,
                page_html,
                products
            )
        )

        seen_page_ids.update(ids)

        print(
            f"Sayfa {pg}: "
            f"urun={len(products)} | "
            f"yeni={len(yeni_ids)} | "
            f"kumulatif={len(seen_page_ids)}"
        )

        time.sleep(0.08)

    return sayfalar


# =========================================================
# FİYAT
# =========================================================

def kart_fiyati_bul(
    html_text,
    product_id,
    product_url=""
):

    soup = BeautifulSoup(
        html_text,
        "html.parser"
    )

    card = soup.find(
        attrs={
            "data-id": str(product_id)
        }
    )

    if card:

        # Duna'nın gerçek bayi satış fiyatı.
        price_node = card.select_one(
            '[data-toggle="price-sell"]'
        )

        if price_node:

            fiyat = tl_fiyat_cevir(
                price_node.get_text(
                    " ",
                    strip=True
                )
            )

            if fiyat:
                return fiyat

        # YEDEK
        matches = re.findall(
            r"([0-9]{1,3}"
            r"(?:\.[0-9]{3})*"
            r"(?:,[0-9]{2})"
            r"|[0-9]+,[0-9]{2})"
            r"\s*(?:TL|₺)",
            card.get_text(
                " ",
                strip=True
            ),
            re.I
        )

        if matches:

            fiyat = tl_fiyat_cevir(
                matches[-1]
            )

            if fiyat:
                return fiyat

    # Ürün detay sayfasından yedek fiyat.
    if product_url:

        try:

            detail_html = sayfa_getir(
                product_url
            )

            detail_soup = BeautifulSoup(
                detail_html,
                "html.parser"
            )

            price_node = detail_soup.select_one(
                '[data-toggle="price-sell"]'
            )

            if price_node:

                fiyat = tl_fiyat_cevir(
                    price_node.get_text(
                        " ",
                        strip=True
                    )
                )

                if fiyat:
                    return fiyat

        except Exception as exc:

            print(
                "Fiyat detay hatasi:",
                product_url,
                exc
            )

    return ""


# =========================================================
# AÇIKLAMA + GÖRSELLER
# =========================================================

def detay_bilgileri(
    product_id,
    url
):

    # Duna/T-Soft'un kendi ürün dil değiştirme servisini çağır.
    turkish_url = tsoft_urun_turkce_url(
        product_id,
        url
    )

    try:
        html_text = sayfa_getir(
            turkish_url,
            referer=url,
            params={
                "language": "tr"
            }
        )

    except Exception as exc:
        print(
            "Detay sayfasi alinamadi:",
            turkish_url,
            exc
        )
        return "", "", [], turkish_url

    soup = BeautifulSoup(
        html_text,
        "html.parser"
    )

    # T-Soft hâlâ alternate TR URL veriyorsa onu da son güvence olarak kullan.
    tr_alternate = ""

    for link in soup.find_all(
        "link",
        attrs={
            "rel": "alternate"
        }
    ):
        hreflang = temizle(
            link.get("hreflang")
        ).lower()

        href = temizle(
            link.get("href")
        )

        if (
            hreflang in {
                "tr",
                "tr-tr"
            }
            and href
        ):
            tr_alternate = urljoin(
                BASE_URL,
                html.unescape(
                    href
                )
            )
            break

    if (
        tr_alternate
        and tr_alternate.rstrip("/")
        != turkish_url.rstrip("/")
    ):
        try:
            html_text = sayfa_getir(
                tr_alternate,
                referer=turkish_url,
                params={
                    "language": "tr"
                }
            )

            soup = BeautifulSoup(
                html_text,
                "html.parser"
            )

            turkish_url = (
                tr_alternate
            )

        except Exception as exc:
            print(
                "UYARI: Alternate TR sayfasi alinamadi:",
                tr_alternate,
                exc
            )

    # Ürün adını Duna'nın kendi Türkçe çıktısından al.
    detail_name = ""

    for selector in [
        "#product-title",
        "h1#product-title",
        "h1[itemprop='name']",
        "h1.product-title",
        "h1"
    ]:
        node = soup.select_one(
            selector
        )

        if node:
            candidate = temizle(
                node.get_text(
                    " ",
                    strip=True
                )
            )

            if candidate:
                detail_name = (
                    candidate
                )
                break

    # H1 yoksa og:title / title kullan.
    if not detail_name:
        og_title = soup.select_one(
            'meta[property="og:title"]'
        )

        if og_title:
            detail_name = temizle(
                og_title.get(
                    "content"
                )
            )

    if (
        not detail_name
        and soup.title
    ):
        detail_name = temizle(
            soup.title.get_text(
                " ",
                strip=True
            )
        )

    # Açıklama / teknik özellik HTML'i doğrudan Duna'dan.
    description = ""

    for selector in [
        "#product-features",
        ".product-detail-description",
        ".product-description",
        ".productDetailDescription",
        "[itemprop='description']",
    ]:
        node = soup.select_one(
            selector
        )

        if (
            node
            and len(
                node.get_text(
                    " ",
                    strip=True
                )
            ) > 30
        ):
            description = str(
                node
            )
            break

    if not description:
        meta_description = soup.select_one(
            'meta[name="description"]'
        )

        if meta_description:
            meta_text = temizle(
                meta_description.get(
                    "content"
                )
            )

            if meta_text:
                description = (
                    "<p>"
                    + html.escape(
                        meta_text
                    )
                    + "</p>"
                )

    images = []

    for img in soup.find_all(
        "img"
    ):
        image_src = (
            img.get("data-src")
            or img.get(
                "data-original"
            )
            or img.get("src")
        )

        if not image_src:
            continue

        image_src = html.unescape(
            image_src
        )

        if image_src.startswith(
            "//"
        ):
            image_src = (
                "https:"
                + image_src
            )

        elif image_src.startswith(
            "/"
        ):
            image_src = (
                BASE_URL
                + image_src
            )

        if (
            "duna.com.tr"
            in image_src
            and (
                "-O."
                in image_src
                or "-B."
                in image_src
            )
            and image_src
            not in images
        ):
            images.append(
                image_src
            )

    return (
        detail_name,
        description,
        images[:5],
        turkish_url
    )


# =========================================================
# XML
# =========================================================

def xml_eleman(
    parent,
    tag,
    value=""
):

    node = etree.SubElement(
        parent,
        tag
    )

    if value is not None:
        node.text = temizle(value)

    return node


def urun_xml_ekle(
    root,
    product,
    page_html
):

    item = etree.SubElement(
        root,
        "item"
    )

    product_id = temizle(
        product.get("id")
    )

    code = temizle(
        product.get("code")
        or product.get("supplier_code")
    )

    name = temizle(
        product.get("name")
    )

    barcode = temizle(
        product.get("barcode")
    )

    brand = temizle(
        product.get("brand")
    )

    quantity = temizle(
        product.get(
            "quantity",
            "0"
        )
    )

    vat = temizle(
        product.get(
            "vat",
            "20"
        )
    )

    category = temizle(
        product.get("category")
    )

    category_path = temizle(
        product.get(
            "category_path"
        )
    )

    relative_url = temizle(
        product.get("url")
    )

    if relative_url.startswith("http"):

        product_url = relative_url

    else:

        product_url = (
            BASE_URL +
            relative_url
        )

    # FİYAT
    price = kart_fiyati_bul(
        page_html,
        product_id,
        product_url
    )

    if not price:

        print(
            f"UYARI: Fiyat bulunamadi | "
            f"{code} | "
            f"{name}"
        )

    # Duna/T-Soft'un kendi Türkçe dil servisini kullan.
    detail_name, description, detail_images, turkish_product_url = (
        detay_bilgileri(
            product_id,
            product_url
        )
    )

    # Türkçe detay adı geldiyse aynen kullan.
    # Gelmediyse PRODUCT_DATA adı yedek kalır; harici çeviri yok.
    if detail_name:
        name = detail_name

    images = []

    source_image = temizle(
        product.get("image")
    )

    if source_image:
        images.append(
            source_image
        )

    for image in detail_images:

        if image not in images:
            images.append(
                image
            )

    # KATEGORİLER
    main_category = ""
    sub_category = ""

    if category_path:

        parts = [
            p.strip()
            for p in category_path.split(">")
            if p.strip()
        ]

        # Tüm Ürün Grupları > El Aletleri > Pense >
        if len(parts) >= 2:
            main_category = parts[1]

        if len(parts) >= 3:
            sub_category = parts[2]

    xml_eleman(
        item,
        "id",
        product_id
    )

    xml_eleman(
        item,
        "code",
        code
    )

    xml_eleman(
        item,
        "label",
        name
    )

    xml_eleman(
        item,
        "stock",
        quantity
    )

    details = etree.SubElement(
        item,
        "details"
    )

    if description:

        details.text = etree.CDATA(
            description
        )

    else:

        details.text = etree.CDATA(
            f"<h2>{html.escape(name)}</h2>"
        )

    xml_eleman(
        item,
        "currency",
        "TL"
    )

    xml_eleman(
        item,
        "price1",
        price
    )

    xml_eleman(
        item,
        "tax",
        vat
    )

    xml_eleman(
        item,
        "barcode",
        barcode
    )

    xml_eleman(
        item,
        "brand",
        brand
    )

    xml_eleman(
        item,
        "mainCategory",
        main_category
    )

    xml_eleman(
        item,
        "category",
        category
    )

    xml_eleman(
        item,
        "subCategory",
        sub_category
    )

    for i in range(5):

        value = (
            images[i]
            if i < len(images)
            else ""
        )

        xml_eleman(
            item,
            f"picture{i + 1}",
            value
        )

    xml_eleman(
        item,
        "sourceUrl",
        turkish_product_url
    )

    print(
        f"Eklendi: "
        f"{code} | "
        f"{name} | "
        f"stok={quantity} | "
        f"fiyat={price}"
    )


# =========================================================
# ANA ÇALIŞMA
# =========================================================

def referans_katalogu_oku(output):
    """Sabit son sağlam referansı ve varsa güncel XML'i kayıp kontrolüne al."""
    baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    ids = {str(x) for x in baseline["ids"]}
    if len(ids) != baseline["product_count"] or len(ids) < MIN_CATALOG_PRODUCTS:
        raise RuntimeError("Geçmiş sağlam katalog referansı geçersiz.")
    prior = set()
    if output.exists():
        previous_root = etree.parse(str(output)).getroot()
        if previous_root.tag != "root":
            raise RuntimeError("Mevcut XML kök yapısı geçersiz.")
        prior = {temizle(x.findtext("id")) for x in previous_root.findall("item")}
        prior.discard("")
    # Güncel dosya eksikse (ör. 384 kayıt), eski sağlam referans geçerlidir.
    # Tam bir yeni katalog yayınlandıktan sonra en güncel sürüm esas alınır.
    reference = prior if len(prior) >= MIN_CATALOG_PRODUCTS else ids
    return reference, prior


def katalog_kayip_kontrolu(ids, reference):
    minimum = max(MIN_CATALOG_PRODUCTS, math.ceil(len(reference) * CATALOG_RETENTION))
    if len(ids) < minimum:
        raise RuntimeError(
            f"XML YAYINLANMADI: {len(ids)} ürün, asgari {minimum}; "
            "katalog eksik, mevcut duna.xml korundu."
        )
    overlap = len(ids & reference)
    if reference and overlap < math.ceil(len(reference) * CATALOG_RETENTION):
        raise RuntimeError(
            f"XML YAYINLANMADI: önceki sağlam katalogdan {len(reference)-overlap} "
            "ürün eksik; mevcut duna.xml korundu."
        )


def sayfa_urun_ids(products, pg):
    ids = [temizle(p.get("id")) for p in products]
    if not ids or not all(ids) or len(set(ids)) != len(ids):
        raise RuntimeError(f"Katalog sayfa {pg}: boş, yinelenen veya eksik ürün kimliği.")
    return set(ids)


def katalog_html_urunleri(html_text, pg):
    products = product_data_bul(html_text)
    markers = len(re.findall(r"PRODUCT_DATA\.push\(\s*JSON\.parse\(", html_text))
    if not sayfa_kategori_mi(html_text) or not products:
        raise RuntimeError(f"Katalog sayfa {pg}: beklenmeyen boş/uygunsuz yanıt; yayın iptal.")
    if markers != len(products):
        raise RuntimeError(f"Katalog sayfa {pg}: ürün verisi ayrıştırma hatası; yayın iptal.")
    return products


def ana_katalog_tara(reference):
    """Geçmiş loglarda 73 sayfada 1744 ürünü veren tek, doğrulanmış katalog."""
    first = sayfa_getir(CATALOG_URL)
    first_products = katalog_html_urunleri(first, 1)
    page_size = len(first_products)
    seen_ids = sayfa_urun_ids(first_products, 1)
    pages = [(1, first, first_products)]
    print(f"Ana katalog: sayfa 1 | yeni={len(seen_ids)}")
    previous_size = page_size

    for pg in range(2, MAX_PAGE + 1):
        # /srv/service/product/products çağrıları geçmişte sürekli 404 verdi.
        # Gerçek ve doğrulanmış sayfalama adresi /all-products?ps=N.
        time.sleep(0.35)
        response = guvenli_get(
            CATALOG_URL, headers={"Referer": CATALOG_URL},
            params={"ps": pg}, allow_404=True,
        )
        if response.status_code == 404:
            # 404, T-Soft'ta son sayfadan sonraki beklenen yanıttır.
            # Ancak tam dolu sayfadan sonra 404 gelirse başka dil parametresiyle
            # tekrar doğrula; kesilen bir listeyi asla normal son sayma.
            if previous_size >= page_size:
                time.sleep(3)
                response = guvenli_get(
                    CATALOG_URL, headers={"Referer": CATALOG_URL},
                    params={"ps": pg, "language": "tr"}, allow_404=True,
                )
            if response.status_code == 404:
                katalog_kayip_kontrolu(seen_ids, reference)
                # Tam sayfadan sonra 404 ancak en az referans kadar ürün
                # toplandıysa kabul edilir; aksi halde erken kesilme olabilir.
                if previous_size >= page_size and len(seen_ids) < len(reference):
                    raise RuntimeError(f"Katalog sayfa {pg}: erken veya belirsiz 404; yayın iptal.")
                print(f"Katalog sonu doğrulandı: {pg-1} sayfa, {len(seen_ids)} ürün.")
                return pages, seen_ids

        products = katalog_html_urunleri(response.text, pg)
        if previous_size < page_size or len(products) > page_size:
            raise RuntimeError(f"Katalog sayfa {pg}: tutarsız sayfa boyutu; yayın iptal.")
        ids = sayfa_urun_ids(products, pg)
        if ids & seen_ids:
            raise RuntimeError(f"Katalog sayfa {pg}: tekrar eden ürünler; sayfalama bozuk, yayın iptal.")
        seen_ids.update(ids)
        pages.append((pg, response.text, products))
        previous_size = len(products)
        print(f"Ana katalog: sayfa {pg} | yeni={len(ids)} | toplam={len(seen_ids)}")

    raise RuntimeError(f"Katalog {MAX_PAGE} sayfa sınırına ulaştı; tamamı doğrulanamadı, yayın iptal.")


def xml_dogrula(root, expected_ids, reference):
    """Katalog sayısı, kimlikler, ürün kodları, stok ve satış fiyatı kontrolü."""
    if root.tag != "root":
        raise RuntimeError("XML kök yapısı geçersiz.")
    items = root.findall("item")
    ids = [temizle(item.findtext("id")) for item in items]
    codes = [temizle(item.findtext("code")) for item in items]
    if len(items) != len(expected_ids) or set(ids) != expected_ids or len(set(ids)) != len(ids):
        raise RuntimeError("XML ürün kimlikleri kaynakla aynı değil; yayın iptal.")
    if not all(codes) or len(set(codes)) != len(codes):
        raise RuntimeError("XML ürün kodu boş veya yinelenmiş; yayın iptal.")
    katalog_kayip_kontrolu(set(ids), reference)
    for item, code in zip(items, codes):
        if not temizle(item.findtext("label")):
            raise RuntimeError(f"Ürün adı eksik: {code}")
        try:
            stock = Decimal(temizle(item.findtext("stock")).replace(",", "."))
            if not stock.is_finite() or stock < 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            raise RuntimeError(f"Stok değeri geçersiz: {code}")
        price_raw = temizle(item.findtext("price1"))
        if price_raw:
            try:
                price = Decimal(price_raw.replace(",", "."))
                if not price.is_finite() or price < 0:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                raise RuntimeError(f"Fiyat değeri geçersiz: {code}")
        else:
            price = Decimal(0)
        if stock > 0 and price <= 0:
            raise RuntimeError(f"Stoklu ürünün bayi fiyatı alınamadı: {code}; yayın iptal.")


def xml_atomik_yayinla(root, expected_ids, reference, output):
    # Aynı dizinde geçici dosya: XML tamamen oluşturulup tekrar okunmadan
    # mevcut canlı dosyaya hiçbir zaman dokunulmaz.
    xml_dogrula(root, expected_ids, reference)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=output.parent, prefix=".duna-", suffix=".xml", delete=False) as f:
            temp = Path(f.name)
            etree.ElementTree(root).write(
                f, pretty_print=True, xml_declaration=True, encoding="UTF-8"
            )
            f.flush()
            os.fsync(f.fileno())
        xml_dogrula(etree.parse(str(temp)).getroot(), expected_ids, reference)
        os.replace(temp, output)
    finally:
        if temp is not None and temp.exists():
            temp.unlink()


def main():
    output = Path("duna.xml")
    reference, prior = referans_katalogu_oku(output)
    print(f"Sağlam referans: {len(reference)} | mevcut XML: {len(prior)}")
    duna_giris_yap()
    # Önce *bütün* katalog sayfalarını doğrula; eksik katalog için detay
    # istekleri yapma ve XML yazma. Kategorileri tekrar taramak gereksizdir:
    # 16.12.2026 başarılı çalışmada 73 ana katalog sayfası = 1744 nihai ürün.
    pages, expected_ids = ana_katalog_tara(reference)
    katalog_kayip_kontrolu(expected_ids, reference)
    root = etree.Element("root")
    for pg, page_html, products in pages:
        print(f"Ürünler işleniyor: sayfa {pg}/{len(pages)} | adet={len(products)}")
        for product in products:
            # Kaynaktan stok gelmezse 0 varsayıp gerçek stoğu sıfırlama.
            if product.get("quantity") is None or not temizle(product.get("quantity")):
                raise RuntimeError(f"Kaynak stok bilgisi eksik: {product.get('id')}")
            urun_xml_ekle(root, product, page_html)
            if HTTP_FAILURE_STREAK >= 3:
                raise RuntimeError("Kaynak ayrıntı isteklerinde art arda hata; yayın iptal.")
            time.sleep(0.30)

    xml_atomik_yayinla(root, expected_ids, reference, output)
    print(f"duna.xml güvenli güncellendi | sayfa={len(pages)} | ürün={len(expected_ids)}")
    kel = [item for item in root.findall("item") if temizle(item.findtext("code")).upper() == "KEL 99439"]
    print(f"KEL 99439 katalogda: {'EVET' if kel else 'HAYIR'}")


if __name__ == "__main__":
    main()
