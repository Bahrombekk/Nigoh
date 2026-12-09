#!/usr/bin/env python3
"""Nigoh — nginx konfiguratsiyasini TAYYOR holda chiqaradi.

Nima uchun skript, qo'lda ko'chiriladigan namuna emas:

HLS "CDN kaliti" ikkita joyda AYNAN bir xil bo'lishi shart — MediaMTX
tomonda (`hlsCDNSecret`, uni servis avtomatik qo'yadi) va nginx
tomonda (`proxy_set_header Authorization "Bearer ..."`). Bundan tashqari
nginx tomoshabin chiptasini o'zi tekshirishi kerak
(`auth_request /_hlsauth` -> /api/auth/hls), aks holda slug'ni bilgan har
kim kamerani ko'ra oladi.

Qo'lda ko'chirilgan namunada aynan shu buzildi: 80-portdagi blok to'g'ri
edi, HTTPS (443) bloki esa docs/DEPLOY.md dagi eski qisqa namunadan
olingan bo'lib, unda na `auth_request`, na Bearer bor edi. Natijada
HTTPS orqali kelgan HLS so'rovlarida MediaMTX sessiyali rejimda qoldi va
manba har uzilganda tomoshabin DOIMIY 401 oldi:

    .../media/hls/<slug>/video1_stream.m3u8?session=...&token=...  -> 401

Lokalda muammo ko'rinmasdi, chunki MEDIA_BASE bo'sh bo'lganda brauzer
videoni to'g'ridan MediaMTX portidan oladi — nginx umuman qatnashmaydi.
Ana o'sha "lokalda ishlaydi, serverda ishlamaydi" farqi shu skript bilan
yopiladi: 80 ham, 443 ham bitta manbadan yaratiladi. Konfiguratsiyada
yana: jurnalga chipta yozilmaydi, HLS keshi o'chiriladi, SSE uchun
buferlash o'chiq, HLS sessiyasi mijoz cookie'siga bog'lanadi (NAT
qo'shnisi chiptasiz ko'rmasin), /media/whep/ ostida faqat WHEP (WHIP —
nashr — va MediaMTX'ning o'z sahifalari yopiq), Let's Encrypt
sertifikatida HSTS (sabablari chiqadigan faylning izohlarida).

Ishlatish (serverda, loyiha ildizidan):

    python scripts/nginx_conf.py > /etc/nginx/sites-available/negoh.conf
    nginx -t && systemctl reload nginx

Domen `.env` dagi MEDIA_BASE dan olinadi; boshqasi kerak bo'lsa
`--domain`. Sertifikat hali yo'q bo'lsa (certbot ishlamagan) `--no-ssl`
bilan faqat 80-portli variant chiqadi. TLS oldingi front proksida tugasa
(server faqat 80 da HTTP oladi, brauzer esa https'da) — `--tls-proxy`:
80-portli blok, lekin redirect'lar va X-Forwarded-Proto `https`, aks holda
brauzer WHEP/HLS redirect'ini mixed-content deb bloklaydi. Front proksi
manzili `--real-ip-from` bilan beriladi — usiz backend hamma tomoshabinni
proksining bitta IP'si deb ko'radi (bir odamning xato paroli hammani
bloklaydi, HLS sessiyasi IP bo'yicha ajralmaydi). Portlar (PORT, HLS_PORT,
WEBRTC_PORT) va kalit servis bilan bir xil bo'lishi uchun `.env`
(`--env`) core.security import qilinishidan OLDIN yuklanadi.

Tarkibi:
    build(...)              to'liq konfiguratsiya matni (80 yoki 80+443)
    media_locations(...)    /media/hls, /_hlsauth, /media/whep bloklari
    api_locations(...)      SSE va qolgan API/konsol bloklari
    load_env(path)          .env ni muhitga o'qiydi (mavjud qiymat ustun)
    HEADER                  "avtomatik yaratilgan" sarlavha va o'rnatish yo'riqnomasi

Ishlatadi: core.security.hls_cdn_secret.
"""
import argparse
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit

BASE_DIR = Path(__file__).resolve().parent.parent      # backend/
ROOT_DIR = BASE_DIR.parent                              # repo ildizi (.env)
sys.path.insert(0, str(BASE_DIR))


def load_env(path: Path) -> None:
    """`.env` ni o'qiydi.

    Servis uni o'zi yuklamaydi (buni docker compose yoki systemd qiladi),
    lekin bu skript ishlab turgan servis bilan BIR XIL qiymatlarni
    ko'rishi shart — aks holda na port, na kalit to'g'ri chiqadi.
    Muhitda allaqachon bor qiymat ustun turadi.
    """
    if not path.exists():
        return
    for satr in path.read_text(encoding="utf-8").splitlines():
        satr = satr.strip()
        if not satr or satr.startswith("#") or "=" not in satr:
            continue
        kalit, _, qiymat = satr.partition("=")
        os.environ.setdefault(kalit.strip(), qiymat.strip().strip("\"'"))


def media_locations(domain: str, api_port: int, hls_port: int,
                    webrtc_port: int, secret: str, scheme: str) -> str:
    """/media/... bloklari — 80 va 443 uchun aynan bir xil matn.

    domain "_" — domensiz (IP bo'yicha) o'rnatma: redirect'lar so'rov
    kelgan manzilga (`$host`) qaytariladi, chunki sayt bir nechta IP'dan
    ochilishi mumkin.
    """
    host = "$host" if domain == "_" else domain
    return f"""
    # ---- HLS video -----------------------------------------------------
    location /media/hls/ {{
        access_log /var/log/nginx/nigoh_media.log nigoh_media;
        # Tomoshabin chiptasi SHU YERDA tekshiriladi (quyidagi /_hlsauth).
        # Pastdagi Bearer sarlavhasi bilan kelgan so'rovni MediaMTX
        # shartsiz o'tkazadi va bizning auth ilgagimizni umuman
        # chaqirmaydi — tekshiruv nginx'ga ko'chmasa slug'ni bilgan har
        # kim kamerani ko'ra olardi.
        auth_request /_hlsauth;

        # "CDN kaliti" — MediaMTX bu sarlavhani ko'rsa SESSIYASIZ ishlaydi
        # va manzillarga na `session=`, na `token=` qo'shadi. Sessiyali
        # rejimda manba qisqa uzilsa MediaMTX HLS muxerini yo'q qiladi,
        # muxer bilan sessiya ham o'ladi va mijoz DOIMIY 401 oladi.
        # Qiymat secret.key'dan hosil qilinadi; MediaMTX tomonda
        # `hlsCDNSecret` xuddi shunga qo'yiladi (media/sync.py).
        proxy_set_header Authorization "Bearer {secret}";

        # Mijoz belgisi (cookie). Chipta faqat master pleylistda keladi,
        # qolganlari sessiya orqali — sessiya faqat (ip, yo'l) bo'lsa bitta
        # NAT ortidagi qo'shni slug'ni bilib chiptasiz ko'rardi. Backend
        # chiptali birinchi so'rovda belgi beradi, shu yerda brauzerga
        # uzatiladi; keyingi so'rovlar faqat shu cookie bilan o'tadi.
        auth_request_set $nigoh_hls_cookie $upstream_http_set_cookie;
        add_header Set-Cookie $nigoh_hls_cookie always;
        # MediaMTX'ga cookie (sessiya cookie'si ham) kerak emas.
        proxy_set_header Cookie "";

        proxy_pass http://127.0.0.1:{hls_port}/;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_buffering off;

        # KESH O'CHIRILADI. MediaMTX master pleylistga
        # `Cache-Control: public, max-age=30` qo'yadi. Manba uzilganda
        # (kameralar RTSP sessiyasini har ~60 soniyada o'zlari uzadi)
        # muxer yo'q bo'ladi va o'lchov shuni ko'rsatdi:
        #
        #     video1_stream.m3u8  -> 401 (muxer yo'q)
        #     index.m3u8          -> 200, LEKIN BRAUZER KESHIDAN
        #
        # Ya'ni pleyerning "masterni qayta yuklab muxerni tiklash" qadami
        # MediaMTX'ga umuman yetmasdi — 30 soniya davomida keshdagi eski
        # javob qaytarilardi va tomoshabin o'sha 30 soniya qora ekran
        # ko'rardi. Segmentni keshlashning ham foydasi yo'q: jonli HLS'da
        # har segment bir marta so'raladi.
        #
        # Faqat Cache-Control almashtiriladi: MediaMTX'ning
        # `Access-Control-Allow-Origin` sarlavhasi o'z holida o'tadi
        # (uni `add_header` bilan takrorlash brauzerda "multiple values"
        # xatosini berardi).
        proxy_hide_header Cache-Control;
        add_header Cache-Control "no-store" always;

        # MediaMTX redirect'lari prefikssiz yoki http:// bilan kelishi
        # mumkin — doim to'liq manzilga keltiramiz, aks holda brauzer
        # Mixed Content deb bloklaydi.
        proxy_redirect ~^(?:https?://[^/]+)?/(?:media/hls/)?(.*)$ {scheme}://{host}/media/hls/$1;
    }}

    # Chipta tekshiruvi — faqat ichki, tashqaridan chaqirilmaydi.
    # 204 — so'rov MediaMTX'ga o'tadi, 401 — rad etiladi.
    location = /_hlsauth {{
        internal;
        proxy_pass http://127.0.0.1:{api_port}/api/auth/hls;
        proxy_pass_request_body off;
        proxy_set_header Content-Length "";
        # Asl manzil va tomoshabin IP'si — chipta shu ikkisiga tekshiriladi.
        proxy_set_header X-Original-URI $request_uri;
        proxy_set_header X-Viewer-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto {scheme};
        # Shu konfiguratsiya Set-Cookie'ni uzatadi — backend sessiyani
        # mijoz belgisiga bog'lasin (users/api.py: hls_auth).
        proxy_set_header X-Nigoh-Hls-Cookie 1;
    }}

    # ---- WebRTC signal (WHEP) ------------------------------------------
    # Faqat o'qish: <yo'l>/whep va uning sessiyasi (<yo'l>/whep/<id>,
    # ICE PATCH / DELETE). Ilgari butun 8889-port ochiq edi: <yo'l>/whip
    # (NASHR — sizib chiqqan ichki chipta bilan kamerani almashtirish)
    # va MediaMTX'ning o'z HTML/JS sahifalari ham tashqaridan ko'rinardi.
    location ~ ^/media/whep/(?<whep_yol>[A-Za-z0-9_~./-]+/whep(?:/[A-Za-z0-9-]+)?)$ {{
        access_log /var/log/nginx/nigoh_media.log nigoh_media;
        proxy_pass http://127.0.0.1:{webrtc_port}/$whep_yol$is_args$args;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_set_header Cookie "";
        proxy_redirect ~^(?:https?://[^/]+)?/(?:media/whep/)?(.*)$ {scheme}://{host}/media/whep/$1;
    }}
    location /media/whep/ {{
        return 404;
    }}
"""


def api_locations(api_port: int, scheme: str) -> str:
    return f"""
    # ---- SSE (jonli hodisalar va skan natijalari) -----------------------
    # Buferlash O'CHIQ bo'lishi SHART: aks holda hodisalar nginx buferida
    # turib qoladi va "jonli" oqim daqiqalab kechikadi.
    location ~ ^/api(/v1)?/events$ {{
        proxy_pass http://127.0.0.1:{api_port};
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto {scheme};
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 24h;
    }}
    location ~ ^/api(/v1)?/devices/scan/[^/]+/events$ {{
        proxy_pass http://127.0.0.1:{api_port};
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto {scheme};
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 1h;
    }}

    # ---- API + konsol (qolgan hamma narsa) ------------------------------
    location / {{
        proxy_pass http://127.0.0.1:{api_port};
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto {scheme};
        proxy_set_header X-Forwarded-For $remote_addr;
    }}
"""


# ---- Jurnal: CHIPTA yozilmaydi ---------------------------------------------
# Oqim manzili `?token=...` bo'lib keladi va nginx standart holda butun
# so'rov satrini jurnalga yozadi. Chipta bir soat amal qiladi, ya'ni
# jurnalni o'qiy oladigan har kim shu muddat ichida kamerani ocha oladi.
# Jurnal ko'pincha zaxiraga ham, monitoringga ham ko'chiriladi — sir uzoq
# yashaydi. `$uri` so'rov satrisiz yo'lni beradi: tashxis uchun yetarli
# (qaysi kamera, qaysi segment), sir esa tushmaydi.
#
# `log_format` faqat http darajasida ruxsat etilgan — server{} ichida
# turganda `nginx -t` "directive is not allowed here" bilan yiqilardi.
# Fayl sites-enabled/ yoki conf.d/ dan http{} ichiga qo'shiladi, ya'ni
# fayl boshidagi direktiva aynan http darajasi.
LOG_FORMAT = """
log_format nigoh_media '$remote_addr - [$time_local] '
                       '"$request_method $uri $server_protocol" '
                       '$status $body_bytes_sent $request_time';
"""

# Server darajasida: location'da o'z add_header'i bo'lsa (/media/hls/)
# nginx bu sarlavhani u yerga meros qilmaydi — sahifalar uchun yetarli.
HSTS = """
    add_header Strict-Transport-Security "max-age=31536000" always;
"""

HEADER = """# Nigoh — nginx konfiguratsiyasi.
# AVTOMATIK YARATILGAN: python scripts/nginx_conf.py
#
# Qo'lda tahrirlamang. HLS "CDN kaliti" bu yerda va MediaMTX
# konfiguratsiyasida AYNAN bir xil bo'lishi shart, tomoshabin chiptasi
# esa `auth_request` orqali tekshirilishi shart — qo'lda ko'chirishda
# aynan shu ikkisi HTTPS blokidan tushib qolgan edi va tomoshabin
# doimiy 401 olardi.
#
# O'rnatish:
#   python scripts/nginx_conf.py > /etc/nginx/sites-available/negoh.conf
#   ln -sf /etc/nginx/sites-available/negoh.conf /etc/nginx/sites-enabled/
#   nginx -t && systemctl reload nginx
#
# Diqqat: WebRTC media (UDP/TCP 8189) nginx'dan o'tmaydi — firewall'da
# to'g'ridan oching.
"""


def build(domain: str, api_port: int, hls_port: int, webrtc_port: int,
          secret: str, ssl: bool, cert_dir: str,
          cert_file: str = "", key_file: str = "", hsts: bool | None = None,
          tls_proxy: bool = False, real_ip_from: tuple[str, ...] | list[str] = ()) -> str:
    """cert_file/key_file berilsa cert_dir o'rniga o'sha fayllar olinadi
    (o'z-o'zini imzolagan sertifikat, scripts/docker_https.py).

    HSTS faqat ishonchli (certbot) sertifikatda: o'z CA'miz mijozga
    o'rnatilmagan bo'lsa HSTS brauzerning "baribir davom etish" yo'lini
    yopadi va sayt umuman ochilmay qoladi. `hsts=None` — cert_file
    berilmagan bo'lsa (certbot) yoqiladi.

    `tls_proxy` — TLS front proksida tugaydi (faqat ssl=False bilan):
    80-portli blok, tashqi sxema esa https. `real_ip_from` — front proksi
    manzillari: $remote_addr ularning X-Forwarded-For'idan tiklanadi.
    """
    if hsts is None:
        hsts = not cert_file
    real_ip = "".join(f"    set_real_ip_from {a};\n" for a in real_ip_from)
    if real_ip:
        real_ip = ("\n    # Front proksi ortidagi haqiqiy tomoshabin manzili.\n" + real_ip
                   + "    real_ip_header X-Forwarded-For;\n    real_ip_recursive on;\n")
    if not ssl:
        tashqi = "https" if tls_proxy else "http"
        api80 = api_locations(api_port, "https" if tls_proxy else "$scheme")
        media80 = media_locations(domain, api_port, hls_port, webrtc_port,
                                  secret, tashqi)
        return HEADER + LOG_FORMAT + f"""
server {{
    listen 80;
    server_name {domain};
{real_ip}{api80}{media80}}}
"""
    media443 = media_locations(domain, api_port, hls_port, webrtc_port,
                               secret, "https")
    return HEADER + LOG_FORMAT + f"""
# 80 -> 443. ACME (certbot) tekshiruvi redirect'dan oldin turadi.
server {{
    listen 80;
    server_name {domain};

    location /.well-known/acme-challenge/ {{
        root /var/www/html;
    }}
    location / {{
        return 301 https://$host$request_uri;
    }}
}}

server {{
    # HTTP/2 SHART: HTTP/1.1 da brauzer bitta domenga 6 tadan ortiq ulanish
    # ochmaydi. Devorda 36 katak (har biri /stream + WHEP + surat) va SSE
    # shu 6 ta navbatda kutadi — 2026-12-04 da yangi serverda butun devor
    # ~1 daqiqa "Qayta urinish"da turib, keyin birdan ochildi.
    # `http2 on;` emas: Ubuntu 24.04 dagi nginx 1.24 uni bilmaydi (1.25.1+).
    listen 443 ssl http2;
    listen [::]:443 ssl http2;
    server_name {domain};

    ssl_certificate     {cert_file or f"{cert_dir}/{domain}/fullchain.pem"};
    ssl_certificate_key {key_file or f"{cert_dir}/{domain}/privkey.pem"};
{real_ip}{HSTS if hsts else ""}{api_locations(api_port, "https")}{media443}}}
"""


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Nigoh uchun tayyor nginx konfiguratsiyasi.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--domain", default="",
                    help="Domen. Berilmasa .env dagi MEDIA_BASE dan olinadi.")
    ap.add_argument("--no-ssl", action="store_true",
                    help="Faqat 80-port (sertifikat hali yo'q bo'lsa).")
    ap.add_argument("--tls-proxy", action="store_true",
                    help="TLS oldingi front proksida tugaydi: faqat 80-port, lekin "
                         "tashqi sxema https (--no-ssl ni o'z ichiga oladi).")
    ap.add_argument("--real-ip-from", action="append", default=[],
                    help="Front proksi IP/CIDR (bir necha marta) — haqiqiy mijoz IP'si "
                         "uning X-Forwarded-For'idan olinadi.")
    ap.add_argument("--cert-dir", default="/etc/letsencrypt/live",
                    help="Sertifikatlar katalogi (standart: certbot).")
    ap.add_argument("--env", default=str(ROOT_DIR / ".env"),
                    help="Sozlamalar fayli (standart: ildizdagi .env).")
    args = ap.parse_args()

    # Chiqish har doim UTF-8: fayl Linux serverga ko'chiriladi, Windows
    # konsolining cp866/cp1251 kodlashi izohlarni buzib yuborardi.
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

    load_env(Path(args.env))

    # Import .env yuklangandan KEYIN: kalit ham, ma'lumotlar katalogi ham
    # servisdagi bilan bir xil bo'lishi kerak.
    from core import security

    domain = args.domain.strip()
    media_base = os.environ.get("MEDIA_BASE", "").strip()
    if not domain and media_base:
        domain = urlsplit(media_base).hostname or ""
    if not domain:
        ap.error("Domen topilmadi: .env da MEDIA_BASE yo'q — --domain bering.")

    ssl = not (args.no_ssl or args.tls_proxy)
    if ssl and media_base and urlsplit(media_base).scheme != "https":
        print("# DIQQAT: .env dagi MEDIA_BASE https:// emas, konfiguratsiya "
              "esa HTTPS uchun yaratildi.\n"
              f"# MEDIA_BASE=https://{domain}/media qilib qo'ying, aks holda "
              "brauzer videoni\n# mixed-content deb bloklaydi.", file=sys.stderr)

    sys.stdout.write(build(
        domain=domain,
        api_port=int(os.environ.get("PORT", "8010")),
        hls_port=int(os.environ.get("HLS_PORT", "8888")),
        webrtc_port=int(os.environ.get("WEBRTC_PORT", "8889")),
        secret=security.hls_cdn_secret(),
        ssl=ssl,
        cert_dir=args.cert_dir.rstrip("/"),
        tls_proxy=args.tls_proxy,
        real_ip_from=args.real_ip_from,
    ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
