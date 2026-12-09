"""8-migratsiya: sub oqim uchun alohida RTSP transporti.

`camera_status.rtsp_udp` butun kamera uchun bitta edi — asosiy oqim ham, sub
ham shu transportda tortilardi. Lekin ikkala oqim kamerada alohida
kodlovchi va ularning tarmoqdagi xulqi har xil bo'lishi mumkin. O'lchov
(2026-12-09, 12/9 km, Dahua): asosiy oqim TCP'da toza, sub esa TCP'da
"error while decoding MB ... bytestream -18" bilan buzilib 30 s da uziladi,
UDP'da ishlaydi. Kamera bitta bayroq bilan UDP'ga o'tkazilsa asosiy oqim
buziladi, qolsa devor katagi umuman ochilmaydi.

`sub_rtsp_udp`: NULL — asosiy oqim bilan bir xil (rtsp_udp), true/false —
sub uchun alohida tanlov. Kamera tahrirlanganda rtsp_udp kabi tushiriladi.

Tarkibi:
    VERSION = 8
    VIEW                        camera_details ning yangi ta'rifi (+ sub_rtsp_udp)
    apply(db)

Jadvallar: camera_status (sub_rtsp_udp), camera_details (view)
Kim ishlatadi: database/migrations/__init__.py (load) -> database/schema.py.
"""

VERSION = 8

VIEW = """
    CREATE VIEW camera_details AS
    SELECT c.id, c.organization_id, c.name, c.slug, c.source_type,
           c.lat, c.lng,
           c.admin_area_id, COALESCE(a.name, 'Belgilanmagan') AS region,
           c.rail_line_id, c.km, c.picket, c.rail_unit_id,
           c.stream_url, c.device_id,
           d.host AS ip, d.rtsp_port AS port, d.username, d.password_enc,
           COALESCE(d.vendor, 'boshqa') AS vendor, d.model, d.firmware,
           d.kind AS device_kind,
           c.rtsp_path, c.sub_path, c.media_node_id AS node_id,
           c.enabled, c.always_on, c.note, c.external_id,
           c.created_at, c.updated_at,
           s.codec, s.sub_codec, s.resolution, s.fps, s.transcode,
           s.sub_bad, s.rtsp_udp, s.sub_rtsp_udp, s.last_seen, s.snapshot_at,
           s.probe_at, s.probe_error
    FROM cameras c
    LEFT JOIN devices d ON d.id = c.device_id
    LEFT JOIN camera_status s ON s.camera_id = c.id
    LEFT JOIN admin_areas a ON a.id = c.admin_area_id
    WHERE c.deleted_at IS NULL"""


def apply(db) -> None:
    db.execute("ALTER TABLE camera_status ADD COLUMN sub_rtsp_udp BOOLEAN")
    db.execute("COMMENT ON COLUMN camera_status.sub_rtsp_udp IS "
               "'Sub oqim transporti: NULL - rtsp_udp bilan bir xil, true - UDP, false - TCP'")
    db.execute("DROP VIEW camera_details")
    db.execute(VIEW)
