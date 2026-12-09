"""MediaMTX chaqiradigan jarayon: bitta yo'l uchun FFmpeg'ni ishga tushiradi.

MediaMTX buni kimdir yo'lni ko'rmoqchi bo'lganda (runOnDemand/runOnInit)
backend/stream_launcher.py orqali chaqiradi:

    python stream_launcher.py <slug>      (yoki MTX_PATH muhit o'zgaruvchisi)

Skript bazadan kamerani topadi va FFmpeg'ni ishga tushiradi. Shu tufayli
`mediamtx.yml` ichida kameralar ro'yxati ham, parollar ham saqlanmaydi —
1000 ta kamera bo'lsa ham konfiguratsiya o'zgarmaydi.

Uch vazifa, yo'l nomiga qarab:

    `<kamera>_h264`  O'GIRISH. Manba MediaMTX'dagi xom yo'l (kamera bilan
                     bitta ulanish yetadi), natija brauzer o'qiy oladigan
                     H.264 (GPU bo'lsa nvenc).
    `<kamera>`       RELAY (qayta kodlashsiz). Manba KAMERANING o'zi. Faqat
                     yo'l konfiguratsiyasi shunday bo'lsa chaqiriladi
                     (sync.relay_path: FFMPEG_ONLY/RTSP_VIA_FFMPEG yoki UDP
                     kamera) — MediaMTX RTSP keepalive yubormaydi va
                     `timeout=60` e'lon qilgan kamera har 60 s da uzadi.
                     RTSP_VIA_FFMPEG bu yerda qayta tekshirilmaydi: MediaMTX
                     ilovadan oldin ko'tarilgan bo'lsa uning muhitida yangi
                     o'zgaruvchi bo'lmaydi va relay jim ishlamay qolardi.
    `wall_<kalit>`   devor mozaikasi: tayyor `_sub` relaylarini bitta
                     katakli oqimga birlashtiradi (walls.mosaic).

`_sub` qo'shimchasi — kameraning ikkinchi oqimi; bazada bunday slug yo'q,
kamera asosiy slug bo'yicha topiladi.

Kamera o'chiq bo'lsa MediaMTX launcher'ni darhol qayta chaqiraveradi —
har 5 soniyada bekorga FFmpeg ochilib, log to'lib ketardi. Shuning uchun
avval arzon TCP tekshiruv; javob bo'lmasa OFFLINE_RETRY_DELAY (30 s)
kutiladi, FFmpeg darhol o'lsa CRASH_RETRY_DELAY (10 s).

Chiqish kodlari: 2 nom yo'q, 3 kamera/devor topilmadi, 4 o'chirilgan,
5 IP yoki sub yo'l yo'q, 6 FFmpeg topilmadi, 8 kamera javob bermadi.

Tarkibi:
    main()                  kirish nuqtasi (stream_launcher.py chaqiradi)
    run_wall(slug)          devor mozaikasi
    camera_reachable(ip, port)  3 s'lik TCP tekshiruv
    load_camera(slug)       bazadan bitta qator (hovuzsiz, single_connection)
    TRANSCODE_SUFFIX        "_h264"

Ishlatadi: camera.media.sync (FFmpeg argumentlari, portlar, Control API),
camera.probe.rtsp_probe, core.security (internal_token), database.cameras,
walls (mosaic, registry)
Kim ishlatadi: backend/stream_launcher.py (MediaMTX jarayoni ichida)
"""
import concurrent.futures
import os
import socket
import subprocess
import sys
import threading
import time

from camera.media import sync
from camera.media.sync import (
    RTSP_PORT,
    SUB_SUFFIX,
    TRANSCODE_MAX_MAIN,
    TRANSCODE_MAX_SUB,
    ffmpeg_path,
    has_nvenc,
    relay_args,
    sub_udp,
    transcode_args,
)
from camera.probe.rtsp_probe import build_rtsp_url
from core import security
from database import cameras, single_connection

# Ikki vazifa bor:
#
#   `<kamera>_h264`  — O'GIRISH. Manba MediaMTX'dagi xom yo'l, natija
#                      brauzer o'qiy oladigan H.264.
#   `<kamera>`       — RELAY (qayta kodlashsiz uzatish). Manba KAMERANING
#                      o'zi. Bu faqat RTSP_VIA_FFMPEG=1 bo'lganda
#                      chaqiriladi; sababi relay_args() izohida —
#                      MediaMTX RTSP keepalive yubormaydi va `timeout=60`
#                      e'lon qilgan kamera har 60 soniyada uzadi.
TRANSCODE_SUFFIX = "_h264"

# Kamera o'chiq bo'lsa MediaMTX (runOnInitRestart) bizni darhol qayta
# ishga tushiraveradi — har 5 soniyada bekorga FFmpeg ochilib, log to'lib
# ketadi. Shu pauzalar urinishlar orasini kengaytiradi.
OFFLINE_RETRY_DELAY = 30.0   # kamera tarmoqdan javob bermasa
CRASH_RETRY_DELAY = 10.0     # FFmpeg darhol o'lib qolsa (manba hali yo'q)


def camera_reachable(ip: str, port: int) -> bool:
    """Kameraga arzon TCP tekshiruv — RTSP ochmasdan tirikligini bilamiz."""
    try:
        sock = socket.create_connection((ip, port or 554), timeout=3)
        sock.close()
        return True
    except OSError:
        return False


def load_camera(slug: str):
    # Qisqa umrli jarayon — hovuz ochmaydi, bitta ulanish yetadi.
    with single_connection() as db:
        row = cameras.get_by_slug(db, slug)
    return row


def _learn_fps(slug: str, camera_id: int, source: str) -> None:
    """Oqim fps'ini o'lchab bazaga yozadi (vaqt bazasi sog'lom bo'lsa)."""
    time.sleep(2)                          # o'girish ulanib olsin
    fps = sync.measure_fps(source)
    if not fps:
        print(f"{slug}: fps aniqlanmadi (vaqt belgilari ishonchsiz) — wallclock qoladi",
              file=sys.stderr)
        return
    try:
        with single_connection() as db:
            cameras.set_measured_fps(db, camera_id, fps)
    except Exception as e:                 # noqa: BLE001 — fon vazifasi, oqimga ta'sir qilmasin
        print(f"{slug}: fps bazaga yozilmadi: {e}", file=sys.stderr)
        return
    print(f"{slug}: fps o'lchandi — {fps:g} (keyingi ochilishda kamera vaqti)", file=sys.stderr)


def camera_timestamps_ok(row, sub: bool) -> bool:
    """O'girishda kameraning o'z vaqt belgilariga ishonsa bo'ladimi.

    Faqat asosiy oqim va pasportda sog'lom kadr tezligi (1-60 fps) bo'lsa.
    fps=0 / noma'lum kamerada vaqt bazasi buzuq bo'lishi mumkin (sync.transcode_args
    izohi: chiqish 99 Mbit/s ga chiqqan) — u holda wallclock qoladi. Sub oqimning
    fps'i alohida saqlanmaydi, shuning uchun u ham wallclock'da.
    """
    if sub or row is None:
        return False
    try:
        fps = float(row["fps"] or 0)
    except (KeyError, IndexError, TypeError, ValueError):
        return False
    return 1 <= fps <= 60


def _ready_set() -> set[str]:
    """MediaMTX'da HOZIR kadr berayotgan yo'llar — API orqali (tez, ffprobe
    yo'q). `ready` + trek bor + bayt kelmoqda bo'lsa, yo'l ishlayapti."""
    try:
        d = sync._api("GET", "/v3/paths/list?itemsPerPage=1000")
    except Exception:
        return set()
    out = set()
    for i in (d or {}).get("items", []):
        if i.get("ready") and i.get("tracks") and i.get("bytesReceived"):
            out.add(i["name"])
    return out


def _warm(names: list[str], port: int, token: str, timeout: float = 6.0) -> None:
    """Sovuq relaylarni parallel ISITADI: bitta kadr o'qib sourceOnDemand'ni
    yoqadi. Faqat tayyor bo'lmagan relaylar uchun chaqiriladi (tayyorlarini
    qayta ochib vaqt yo'qotmaymiz)."""
    exe = ffmpeg_path()
    if not exe or not names:
        return

    def touch(name: str) -> None:
        url = f"rtsp://127.0.0.1:{port}/{name}?token={token}"
        try:
            subprocess.run(
                [exe, "-hide_banner", "-loglevel", "error",
                 "-rtsp_transport", "tcp", "-timeout", "4000000",
                 "-i", url, "-frames:v", "1", "-f", "null", "-"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=timeout)
        except Exception:
            pass

    with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(16, len(names))) as ex:
        list(ex.map(touch, names))


def run_wall(slug: str) -> int:
    """Devor (mozaika): bir necha kameraning LOKAL relay yo'lini bitta
    katakli oqimga birlashtirib MediaMTX'ga publish qiladi.

    Kamera bilan to'g'ridan ishlamaymiz — MediaMTX orqa xonda ushlab
    turgan `<slug>_sub` relayidan o'qiymiz (arxitektura: relay o'rtada).
    Faqat HOZIR kadr beradigan relaylar real katak bo'ladi; qolgani qora
    katak, shunda bitta o'lik kamera butun mozaikani yiqitmaydi.
    """
    from walls import mosaic
    from walls import registry as walls
    key = slug[len("wall_"):]
    info = walls.wall_relays(key)
    if info is None:
        print(f"Devor topilmadi: {slug}", file=sys.stderr)
        return 3
    relays = info["relays"]
    if not any(relays):
        print(f"{slug}: birorta tirik kamera yo'q", file=sys.stderr)
        return 3
    token = security.internal_token()

    # Qaysi relay ayni damda kadr beradi. Tayyorlarini API'dan darhol
    # olamiz (ffprobe yo'q — tez); sovuqlarini isitamiz va qayta tekshiramiz.
    # xstack kadr bermagan kirishni abadiy kutgani uchun faqat kadr
    # berayotganlar real katak bo'ladi, qolgani qora.
    alive = sorted({n for n in relays if n})
    flowing = _ready_set() & set(alive)
    cold = [n for n in alive if n not in flowing]
    if cold:
        _warm(cold, RTSP_PORT, token)
        flowing = _ready_set() & set(alive)
    sources = [
        f"rtsp://127.0.0.1:{RTSP_PORT}/{n}?token={token}"
        if (n and n in flowing) else None
        for n in relays
    ]
    live = sum(1 for s in sources if s)
    if live == 0:
        print(f"{slug}: birorta relay tayyor emas", file=sys.stderr)
        time.sleep(CRASH_RETRY_DELAY)
        return 3

    exe = ffmpeg_path()
    if not exe:
        print("FFmpeg topilmadi — PATH ga qo'shing", file=sys.stderr)
        return 6
    dest = f"rtsp://127.0.0.1:{RTSP_PORT}/{slug}?token={token}"
    args = mosaic.mosaic_args(sources, cols=info["cols"], rows=info["rows"],
                              dst_url=dest, gpu=has_nvenc())
    print(f"{slug}: {info['cols']}x{info['rows']} mozaika · {live} tirik katak "
          f"({'GPU' if has_nvenc() else 'CPU'})", file=sys.stderr)
    started = time.monotonic()
    process = subprocess.Popen([exe] + args)
    try:
        code = process.wait()
        if code != 0 and time.monotonic() - started < 5:
            time.sleep(CRASH_RETRY_DELAY)
        return code
    except KeyboardInterrupt:
        process.terminate()
        try:
            return process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            return 1


def main() -> int:
    slug = (sys.argv[1] if len(sys.argv) > 1 else os.environ.get("MTX_PATH", "")).strip()
    if not slug:
        print("Kamera nomi berilmadi", file=sys.stderr)
        return 2

    # Devor mozaikasi — kamera emas, alohida tarmoq.
    if slug.startswith("wall_"):
        return run_wall(slug)

    ogirish = slug.endswith(TRANSCODE_SUFFIX)
    if ogirish:
        lookup = slug[: -len(TRANSCODE_SUFFIX)]
    else:
        # Relay: yo'l nomining o'zi.
        #
        # Bu yerda RTSP_VIA_FFMPEG ni QAYTA TEKSHIRMAYMIZ. Sababi: bu
        # skriptni MediaMTX ishga tushiradi, MediaMTX esa ilovadan oldin
        # ko'tarilgan bo'lishi mumkin va uning muhitida yangi
        # o'zgaruvchi bo'lmaydi — natijada relay jim ishlamay qolardi
        # (o'lchovda aynan shu bo'ldi: "command exited with code 7"
        # aylanib turdi). Qaror YO'L KONFIGURATSIYASIDA: MediaMTX
        # launcher'ni faqat biz `runOnDemand` qilib sozlagan yo'l uchun
        # chaqiradi, shablon yo'l esa faqat `_h264` ga mos keladi.
        lookup = slug

    # `<kamera>_sub` (yoki `<kamera>_sub_h264`) — sub-oqim. Bazada bunday
    # slug yo'q (sub asosiy kameraning ikkinchi oqimi), shuning uchun
    # kamera asosiy slug bo'yicha qidiriladi.
    sub = lookup.endswith(SUB_SUFFIX)
    db_slug = lookup[: -len(SUB_SUFFIX)] if sub else lookup

    row = load_camera(db_slug)
    if row is None:
        print(f"Kamera topilmadi: {db_slug}", file=sys.stderr)
        return 3
    if not row["enabled"]:
        print(f"Kamera o'chirilgan: {slug}", file=sys.stderr)
        return 4
    if not row["ip"]:
        print(f"Kamerada IP yo'q: {slug}", file=sys.stderr)
        return 5

    # Kamera tarmoqdan javob bermasa FFmpeg'ni ochishning ma'nosi yo'q —
    # baribir 404 bilan o'ladi. Kutamiz, keyin MediaMTX qayta chaqiradi.
    if not camera_reachable(row["ip"], row["port"]):
        print(f"{slug}: kamera javob bermayapti ({row['ip']}:{row['port'] or 554}) — "
              f"{int(OFFLINE_RETRY_DELAY)} soniyadan keyin qayta uriniladi",
              file=sys.stderr)
        time.sleep(OFFLINE_RETRY_DELAY)
        return 8

    # Manba — kameraning o'zi emas, MediaMTX'dagi xom yo'l: kamera bilan
    # bitta ulanish yetadi, uni ham xom, ham o'girilgan ko'rinishda beramiz.
    # Ichki chipta shart: auth endi IP'ga qarab ruxsat bermaydi (proksi
    # ortida hamma 127.0.0.1 bo'lib ko'rinadi).
    auth = f"?token={security.internal_token()}"
    destination = f"rtsp://127.0.0.1:{RTSP_PORT}/{slug}{auth}"
    if ogirish:
        # Manba — MediaMTX'dagi xom yo'l: kamera bilan bitta ulanish
        # yetadi, uni ham xom, ham o'girilgan ko'rinishda beramiz.
        source = f"rtsp://127.0.0.1:{RTSP_PORT}/{lookup}{auth}"
    else:
        # Relay — manba kameraning o'zi.
        yol = (row["sub_path"] if sub else row["rtsp_path"]) or "/"
        if sub and not row["sub_path"]:
            print(f"{slug}: kamerada sub yo'l yo'q", file=sys.stderr)
            return 5
        source = build_rtsp_url(row["ip"], row["port"], yol,
                                row["username"] or "",
                                security.decrypt(row["password_enc"]))

    exe = ffmpeg_path()
    if not exe:
        print("FFmpeg topilmadi — PATH ga qo'shing", file=sys.stderr)
        return 6

    # Transport faqat KAMERAGA ulanishga tegishli. O'girish zanjirining
    # manbasi lokal xom yo'l (127.0.0.1) — u yerda TCP har doim ishlaydi,
    # UDP esa ortiqcha paket yo'qotish demakdir.
    # Sub oqimning o'z tanlovi bo'lishi mumkin (sync.sub_udp).
    udp = (sub_udp(row["rtsp_udp"], row.get("sub_rtsp_udp")) if sub
           else bool(row["rtsp_udp"])) and not ogirish
    if ogirish:
        # Sub oqim kichik (odatda <= D1) — unga asosiy oqimning chegarasi
        # keraksiz. Sifatni `-cq` belgilaydi, bu faqat yuqori chegara
        # (media.sync.TRANSCODE_MAX_* izohiga qarang).
        args = transcode_args(
            source, destination, gpu=has_nvenc(),
            maxrate=TRANSCODE_MAX_SUB if sub else TRANSCODE_MAX_MAIN,
            main=not sub, camera_ts=camera_timestamps_ok(row, sub))
        print(f"{slug}: H.264 ga o'girilmoqda ({'GPU' if has_nvenc() else 'CPU'}"
              f"{', kamera vaqti' if camera_timestamps_ok(row, sub) else ''})",
              file=sys.stderr)
    else:
        args = relay_args(source, destination, udp=udp)
        print(f"{slug}: kameradan FFmpeg orqali uzatilmoqda (qayta kodlashsiz"
              f"{', UDP' if udp else ''})", file=sys.stderr)

    # FFmpeg shu jarayonning o'rnini egallaydi — MediaMTX uni to'g'ridan
    # to'g'ri boshqaradi (to'xtatish signali ham to'g'ri yetib boradi).
    started = time.monotonic()
    process = subprocess.Popen([exe] + args)
    # fps noma'lum asosiy oqim: hozir wallclock bilan ochildi, fonda fps
    # o'lchanadi (MediaMTX'dagi allaqachon ochiq xom yo'ldan — kameraga
    # qo'shimcha ulanish yo'q) va bazaga yoziladi: keyingi safar kamera vaqti.
    if ogirish and not sub and not camera_timestamps_ok(row, sub):
        threading.Thread(target=_learn_fps, args=(slug, row["id"], source),
                         daemon=True).start()
    try:
        code = process.wait()
        # Darhol o'lib qoldi (masalan, xom yo'l hali tayyor emas) — restart
        # sikli tezlashib ketmasin, ozroq nafas olamiz.
        if code != 0 and time.monotonic() - started < 5:
            time.sleep(CRASH_RETRY_DELAY)
        return code
    except KeyboardInterrupt:
        process.terminate()
        try:
            return process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            return 1


if __name__ == "__main__":
    sys.exit(main())
