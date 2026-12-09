"""Sub oqim uchun alohida transport (0008_sub_transport.py)."""
from camera.media import sync


def _cam(**kw):
    cam = {"slug": "k", "ip": "10.0.0.1", "port": 554, "rtsp_path": "/main",
           "sub_path": "/sub", "username": "", "password": "", "always_on": True,
           "rtsp_udp": False, "sub_rtsp_udp": None}
    cam.update(kw)
    return cam


def test_sub_udp_none_asosiyga_ergashadi():
    assert sync.sub_udp(False, None) is False
    assert sync.sub_udp(True, None) is True


def test_sub_udp_alohida_tanlov_ustun():
    assert sync.sub_udp(False, True) is True
    assert sync.sub_udp(True, False) is False


def test_sub_variant_transportni_oladi():
    # 12/9 km holati: asosiy TCP, sub UDP.
    sub = sync.sub_variant(_cam(rtsp_udp=False, sub_rtsp_udp=True))
    assert sub["slug"] == "k" + sync.SUB_SUFFIX
    assert sub["rtsp_udp"] is True
    assert sync.sub_variant(_cam(rtsp_udp=True))["rtsp_udp"] is True


def test_sub_yoli_mediamtx_da_udp():
    sub = sync.sub_variant(_cam(sub_rtsp_udp=True))
    conf = sync.source_path(sub)
    # UDP kamera har doim FFmpeg relay orqali (sync.source_path izohi).
    assert conf.get("runOnDemand") or conf.get("rtspTransport") == "udp"
