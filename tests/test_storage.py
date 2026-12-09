import json
import math

import pytest

from config_editor import storage
from config_editor.fleet import Fleet, discover

GB = storage.GB

CONFIG = """[System]
stationID: {sid}
latitude: 33.58

[Capture]
data_dir: {data}
width: 1920
height: 1080
fps: 25.0
save_frames: true
continuous_capture: true
raw_video_save: true
{mbps}extra_space_gb: 120
video_days_to_keep: 14
quota_management_enabled: true
rms_data_quota: 965
arch_dir_quota: 10
bz2_files_quota: 10
continuous_capture_quota: 681
log_files_quota: 0.2
"""


def fleet_of(tmp_path, n=6, mbps="27", total_gb=7392):
    root = tmp_path / "Stations"
    for i in range(n):
        sid = "US005%s" % "ABCDEF"[i]
        (root / sid).mkdir(parents=True)
        (root / sid / ".config").write_text(CONFIG.format(
            sid=sid, data=tmp_path / "RMS_data" / sid,
            mbps="raw_video_bitrate_mbps: %s\n" % mbps if mbps else ""))
    fleet = Fleet.load(discover(root, tmp_path / "no-rms"), tmp_path / "no-rms")
    disk = lambda path: {"key": 1, "mount": str(tmp_path / "RMS_data"), "total_gb": total_gb, "free_gb": 100.0}
    return fleet, disk


def test_reserve_mirrors_rms(tmp_path):
    fleet, disk = fleet_of(tmp_path, n=1)
    s = storage.plan(fleet, disk)["disks"][0]["stations"][0]
    assert s["video_gb"] == pytest.approx(86400 * 27e6 / 8 / GB)        # continuous: a whole day
    assert s["video_gb"] == pytest.approx(271.57, abs=0.01)             # what the patched RMS logs
    assert s["ff_gb"] == pytest.approx(s["night_hours"] * 3600 * 25 / 256 * 1920 * 1080 * 4 / GB)
    assert s["reserve_gb"] == pytest.approx(s["video_gb"] + s["ff_gb"] + 3 + 120)
    assert s["video_days"] == pytest.approx(681 / s["video_gb"])        # ~2.5 days, not video_days_to_keep 14
    assert s["capt_gb"] == pytest.approx(965 - 681 - 10 - 10 - 0.2)


def test_night_only_capture_budgets_the_night(tmp_path):
    fleet, disk = fleet_of(tmp_path, n=1)
    fleet.apply("Capture", "continuous_capture", {"US005A": "false"}, backup=False)
    s = storage.plan(fleet, disk)["disks"][0]["stations"][0]
    assert s["video_hours"] == s["night_hours"] < 24
    assert s["video_gb"] == pytest.approx(s["night_hours"] * 3600 * 27e6 / 8 / GB)


def test_longest_night():
    assert 12 < storage.longest_night_hours(33.58) < 14.5
    assert storage.longest_night_hours(-33.58) == pytest.approx(storage.longest_night_hours(33.58))
    assert storage.longest_night_hours(80) == 24.0
    assert storage.longest_night_hours(0) == pytest.approx(12 - 2 * 5.43 / 15 / math.cos(math.radians(23.44)), abs=0.05)


def test_shortest_night():
    assert storage.longest_night_hours(33.58, shortest=True) == pytest.approx(9.0, abs=0.3)
    assert storage.longest_night_hours(-33.58, shortest=True) == pytest.approx(
        storage.longest_night_hours(33.58, shortest=True))
    assert storage.longest_night_hours(0, shortest=True) == pytest.approx(storage.longest_night_hours(0), abs=0.01)


def test_shared_disk_overcommitted_is_flagged_and_suggestion_fits(tmp_path):
    fleet, disk = fleet_of(tmp_path)
    g = storage.plan(fleet, disk)["disks"][0]
    assert g["judgeable"] and g["fits"] is False
    assert g["sum_quota_gb"] == 6 * 965
    checks = storage.checks(fleet, disk)
    assert len(checks) == 1 and checks[0]["option"] == "rms_data_quota" and "6 stations" in checks[0]["message"]

    sug = g["suggestion"]
    assert sug["ok"]
    per = sug["per_station_gb"]
    # the waiting stills are in the quota and in the reserve (3 GB + extra_space_gb 120): once
    assert g["stills_twice_gb"] == pytest.approx(6 * g["stations"][0]["stills_gb"]) and g["stills_twice_gb"] > 6 * 3
    assert 6 * per + g["sum_reserve_gb"] - g["stills_twice_gb"] <= 7392 * (1 - storage.DISK_MARGIN)
    assert 6 * (per + 1) + g["sum_reserve_gb"] - g["stills_twice_gb"] > 7392 * (1 - storage.DISK_MARGIN)
    a = sug["stations"]["US005A"]
    assert a["rms_data_quota"] == per
    assert a["continuous_capture_quota"] == 681 + per - 965   # the captured/archive/log split is kept

    for sid, v in sug["stations"].items():
        for k in ("rms_data_quota", "continuous_capture_quota"):
            fleet.apply("Capture", k, {sid: str(v[k])}, backup=False)
    assert storage.plan(fleet, disk)["disks"][0]["fits"] is True
    assert storage.checks(fleet, disk) == []


def test_without_declared_bitrate_nothing_is_judged(tmp_path):
    fleet, disk = fleet_of(tmp_path, mbps=None)
    g = storage.plan(fleet, disk)["disks"][0]
    assert all(s["needs_mbps"] for s in g["stations"])
    assert not g["judgeable"] and g["fits"] is None and g["suggestion"] is None
    assert storage.checks(fleet, disk) == []


def test_fleet_checks_include_the_disk(tmp_path, monkeypatch):
    fleet, disk = fleet_of(tmp_path)
    monkeypatch.setattr(storage, "disk_of", disk)
    monkeypatch.setattr(storage.checks, "__defaults__", (disk,))
    assert any(c["station"].startswith("disk ") for c in fleet.matrix()["checks"])


def test_camera_bitrate_hint(tmp_path):
    (tmp_path / "camera_settings.json").write_text(json.dumps({"init": [
        ["SetParam", "Encode", "Video", "BitRateControl", "CBR"],
        ["SetParam", "Encode", "Video", "BitRate", "21504"]]}))
    assert storage.camera_bitrate_mbps(tmp_path, "./missing.json") == pytest.approx(21.504)
    assert storage.camera_bitrate_mbps(tmp_path / "nowhere", None) is None


def test_disk_of_walks_up_to_an_existing_dir(tmp_path):
    d = storage.disk_of(str(tmp_path / "not" / "yet"))
    assert d is not None and d["total_gb"] > 0
    assert d["key"] == storage.disk_of(str(tmp_path))["key"]


def _write(path, nbytes, head=b""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(head + b"\0" * (nbytes - len(head)))


def _png_head(w, h):
    return b"\x89PNG\r\n\x1a\n" + (13).to_bytes(4, "big") + b"IHDR" + w.to_bytes(4, "big") + h.to_bytes(4, "big")


def _jpg_head(w, h):
    # SOI, an APP0 segment to skip, then SOF0 with height/width
    app0 = b"\xff\xe0" + (16).to_bytes(2, "big") + b"JFIF\0" + b"\0" * 9
    sof0 = b"\xff\xc0" + (17).to_bytes(2, "big") + b"\x08" + h.to_bytes(2, "big") + w.to_bytes(2, "big")
    return b"\xff\xd8" + app0 + sof0


def test_measure_per_night_sizes(tmp_path):
    data = tmp_path / "RMS_data" / "XX0001"
    MB = 1024 ** 2
    # six nights, the 3rd restarted once (two directories); the newest dir is still filling
    nights = ["20260920_020000_1", "20260921_020000_1", "20260922_020000_1", "20260922_060000_1",
              "20260923_020000_1", "20260924_020000_1", "20260925_020000_1"]
    for i, n in enumerate(nights):
        _write(data / "CapturedFiles" / ("XX0001_" + n) / "FF.fits", 10 * MB if i < len(nights) - 1 else 1 * MB)
        _write(data / "ArchivedFiles" / ("XX0001_" + n) / "a.fits", 2 * MB)
        _write(data / "ArchivedFiles" / ("XX0001_%s_imgdata.tar.bz2" % n), 1 * MB)
        _write(data / "ArchivedFiles" / ("XX0001_%s_metadata.tar.bz2" % n), 1 * MB)
    # stills: ten 1,000x500 PNGs an hour of 100..1000 kB, the newest hour still filling
    for h in range(8):
        for i in range(10):
            _write(data / "FramesFiles" / "2026" / "20260925-268" / ("20260925-268_%02d" % h) / ("s%d.png" % i),
                   (i + 1) * 100_000 if h < 7 else 5 * MB, _png_head(1000, 500))
    for d in ("20260921", "20260922", "20260923", "20260924", "20260925"):
        _write(data / "FramesFiles" / ("XX0001_%s-020000_to_%s-120000_frames_timelapse.tar" % (d, d)), 3 * MB)
    m = storage.measure(str(data), "XX0001", {})
    assert m["sessions"] == pytest.approx(7 / 6)
    assert m["captured_gb"] == pytest.approx(10 * MB / GB * 7 / 6)          # per night, both sessions
    assert m["archived_gb"] == pytest.approx(2 * MB / GB * 7 / 6)
    assert m["bz2_gb"] == pytest.approx(2 * MB / GB * 7 / 6)
    assert m["bz2_files_per_session"] == 2
    assert m["frames_gb"] == pytest.approx(3 * MB / GB)
    png = m["stills"]["png"]
    assert (png["width"], png["height"]) == (1000, 500) and png["files"] == 70   # the newest hour skipped
    assert png["modes"]["x"]["files"] == 70                                      # no _d / _n in the names
    assert png["bpp"] == pytest.approx(1_000_000 / 500_000)                      # 90th percentile: 1,000 kB
    assert "jpg" not in m["stills"]
    assert m["times_gb"] is None and m["logs_gb"] is None                    # nothing there


def test_sim_inputs_and_background_measure(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "MEASURE_CACHE", tmp_path / "measured.json")
    monkeypatch.setattr(storage, "_measured", None)
    fleet, disk = fleet_of(tmp_path, n=2)
    fleet.apply("Capture", "capt_dirs_to_keep", {"US005A": "14"}, backup=False)
    r = storage.sim_inputs(fleet, disk)
    g = r["disks"][0]
    assert len(g["stations"]) == 2 and g["total_gb"] == 7392
    a, b = g["stations"]
    assert a["measured"] is None                                             # not measured yet
    assert a["settings"]["raw_video_bitrate_mbps"] == 27 and a["settings"]["continuous_capture"] is True
    assert a["settings"]["capt_dirs_to_keep"] == 14 and b["settings"]["capt_dirs_to_keep"] == 8   # RMS default
    assert a["present"]["capt_dirs_to_keep"] and not b["present"]["capt_dirs_to_keep"]
    assert storage.stale(fleet)
    storage.measure_all(fleet)
    assert not storage.stale(fleet)
    r = storage.sim_inputs(fleet, disk)
    assert r["disks"][0]["stations"][0]["measured"] is not None
    assert (tmp_path / "measured.json").is_file()


def test_old_measurements_are_not_used(tmp_path, monkeypatch):
    """A cache written before a size was measured must not feed the page zeros."""
    fleet, disk = fleet_of(tmp_path, n=1)
    key = storage._jobs(fleet)[0][0]
    cache = tmp_path / "measured.json"
    cache.write_text(json.dumps({key: {"at": __import__("time").time(), "sizes": {"captured_gb": 30.0}}}))
    monkeypatch.setattr(storage, "MEASURE_CACHE", cache)
    monkeypatch.setattr(storage, "_measured", None)
    assert storage.stale(fleet)
    assert storage.sim_inputs(fleet, disk)["disks"][0]["stations"][0]["measured"] is None
    storage.measure_all(fleet)
    assert not storage.stale(fleet)
    assert "stills" in storage.sim_inputs(fleet, disk)["disks"][0]["stations"][0]["measured"]


def test_image_size(tmp_path):
    (tmp_path / "a.png").write_bytes(_png_head(1920, 1080) + b"\0" * 100)
    (tmp_path / "a.jpg").write_bytes(_jpg_head(1920, 1080) + b"\0" * 100)
    (tmp_path / "x.png").write_bytes(b"not an image")
    assert storage.image_size(tmp_path / "a.png") == (1920, 1080)
    assert storage.image_size(tmp_path / "a.jpg") == (1920, 1080)
    assert storage.image_size(tmp_path / "x.png") is None


def test_stills_options_reach_the_simulator(tmp_path):
    fleet, disk = fleet_of(tmp_path, n=1)
    fleet.apply("Capture", "frame_file_type", {"US005A": "PNG"}, backup=False)
    st = storage.sim_inputs(fleet, disk)["disks"][0]["stations"][0]
    assert st["settings"]["frame_file_type"] == "png"                   # as RMS reads it: lower-cased
    assert st["settings"]["frame_save_aligned_interval"] == 5.0 and not st["present"]["frame_save_aligned_interval"]
    assert (st["width"], st["height"]) == (1920, 1080)


def test_disk_size_excludes_the_root_reserve(tmp_path):
    import os
    d = storage.disk_of(str(tmp_path))
    st = os.statvfs(tmp_path)
    used = (st.f_blocks - st.f_bfree) * st.f_frsize / GB
    assert d["total_gb"] == pytest.approx(used + d["free_gb"], rel=1e-6)    # what RMS can fill
    assert d["reserved_gb"] == pytest.approx((st.f_bfree - st.f_bavail) * st.f_frsize / GB)


def _png16_head(w, h):
    return _png_head(w, h) + bytes([16])


def test_stacked_stills_are_measured_as_what_they_are_per_mode(tmp_path):
    """frame_stack saves 16-bit PNGs whatever frame_file_type says, and a day frame is
    twice a night one: the type comes from the files, the size per mode."""
    data = tmp_path / "RMS_data" / "XX0001"
    for h in range(6):
        day = h >= 3
        for i in range(10):
            _write(data / "FramesFiles" / "2026" / "20261205-339" / ("20261205-339_%02d" % h) /
                   ("XX0001_20261205_%02d00%02d_000_%s.png" % (h, i, "d" if day else "n")),
                   4_000_000 if day else 2_000_000, _png16_head(1000, 500))
    st = storage.measure(str(data), "XX0001", {})["stills"]
    assert set(st) == {"png16"}
    assert st["png16"]["modes"]["n"]["bpp"] == pytest.approx(4.0) and st["png16"]["modes"]["n"]["files"] == 30
    assert st["png16"]["modes"]["d"]["bpp"] == pytest.approx(8.0) and st["png16"]["modes"]["d"]["files"] == 20


def test_a_mode_without_files_now_is_remembered(tmp_path):
    now = 1_800_000_000.0
    day = {"png16": {"bpp": 2.4, "mb": 5, "width": 1920, "height": 1080, "files": 9,
                     "modes": {"d": {"bpp": 2.4, "files": 9, "at": now - 86400}}}}
    night = {"png16": {"bpp": 1.0, "mb": 2, "width": 1920, "height": 1080, "files": 5,
                       "modes": {"n": {"bpp": 1.0, "files": 5}}}}
    got = storage._remember_stills(json.loads(json.dumps(night)), day, now)
    assert got["png16"]["modes"]["n"]["at"] == now
    assert got["png16"]["modes"]["d"] == {"bpp": 2.4, "files": 9, "at": now - 86400}
    # ... but not for ever, and a type gone from the disk comes back whole
    old = {"jpg": {"width": 1920, "height": 1080, "modes": {"d": {"bpp": 0.1, "files": 3, "at": now - 86400},
                                                             "n": {"bpp": 0.2, "files": 3, "at": now - 40 * 86400}}}}
    got = storage._remember_stills(json.loads(json.dumps(night)), old, now)
    assert set(got["jpg"]["modes"]) == {"d"} and got["jpg"]["width"] == 1920


def test_measured_video_rate(tmp_path):
    data = tmp_path / "RMS_data" / "XX0001"
    for h, mb in enumerate((450, 9000, 4500, 100)):          # the newest hour is still filling
        _write(data / "VideoFiles" / "2026" / "20261205-339" / ("20261205-339_%02d" % h) / "v.mkv", mb * 1000)
    assert storage.measure(str(data), "XX0001", {})["video_mbps"] == pytest.approx(9_000_000 * 8 / 3600 / 1e6)
    assert storage.measure(str(tmp_path / "none"), "XX0001", {})["video_mbps"] is None


def test_other_data_is_the_used_space_that_is_not_the_stations(tmp_path):
    import os
    a, b = tmp_path / "RMS_data" / "A", tmp_path / "RMS_data" / "B"
    a.mkdir(parents=True); b.mkdir()
    trees = {str(a): 100 * GB, str(b): 50 * GB}
    st = os.statvfs(tmp_path)
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    # the same directory twice, and one inside another, count once
    o = storage.disk_other([str(a), str(b), str(a), str(a / "sub")], [],
                           tree=lambda paths: sum(trees[p] for p in paths))
    assert o["rms_gb"] == pytest.approx(150) and o["other_gb"] == pytest.approx(max(0, used / GB - 150))
    assert o["podsky"] is None
    assert storage.disk_other([str(tmp_path / "nowhere")], []) is None


def test_podsky_growth_is_projected_from_its_recent_days(tmp_path):
    state = tmp_path / "podsky"
    MB = 1024 ** 2
    for i in range(4):                                       # four days of 10 kept: six more to come
        _write(state / "days" / ("2026120%d" % (i + 1)) / "pod.loss", (3 if i < 3 else 1) * MB)
    for i in range(31):                                      # more nights than kept: steady
        _write(state / "nights" / ("202611%02d" % (i + 1)) / "maps.bin", 1 * MB)
    p = storage.podsky_state(str(state), tree=lambda paths: 41 * MB)
    assert p["gb"] == pytest.approx(41 * MB / GB)
    assert p["grows_gb"] == pytest.approx((10 * 3 - 10) * MB / GB)
    assert storage.podsky_state(str(tmp_path / "none")) is None


def test_other_data_counts_against_the_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "MEASURE_CACHE", tmp_path / "measured.json")
    monkeypatch.setattr(storage, "_measured", None)
    fleet, disk = fleet_of(tmp_path, n=6, total_gb=20000)
    g = storage.plan(fleet, disk)["disks"][0]
    room = g["total_gb"] - g["sum_quota_gb"] - g["sum_reserve_gb"] + g["stills_twice_gb"]
    assert g["fits"] and room > 10
    storage._cache()[storage._disk_key(g["mount"])] = {
        "at": 1.0, "v": storage.MEASURE_VERSION,
        "other": {"other_gb": room, "used_gb": 0, "rms_gb": 0,
                  "podsky": {"dir": "x", "gb": 20.0, "grows_gb": 5.0}}}
    g2 = storage.plan(fleet, disk)["disks"][0]
    assert g2["other_gb"] == pytest.approx(room + 5) and g2["fits"] is False
    assert g2["suggestion"]["per_station_gb"] < g["suggestion"]["per_station_gb"]
    msg = storage.checks(fleet, disk)[0]["message"]
    assert "not RMS's (podsky 20 GB, growing to 25)" in msg
    assert storage.sim_inputs(fleet, disk)["disks"][0]["other"]["projected_gb"] == pytest.approx(room + 5)


def test_waiting_stills_as_the_page_counts_them(tmp_path):
    s = {"save_frames": True, "frame_stack": 8, "frame_file_type": "jpg", "frame_interval": 5.0, "jpgs_quality": 90,
         "width": 1920, "height": 1080, "continuous": True, "night_hours": 13.26, "night_hours_min": 8.76,
         "quota_on": True, "extra_gb": 68, "quotas": {"continuous_capture_quota": 72}}
    px = 1920 * 1080
    # 16-bit stacks, day measured on one station of the disk and night never seen: the
    # largest day p90, the night estimate, mixed for the longest day, 25 h of them
    seen = [{"png16": {"modes": {"d": {"bpp": 2.2, "files": 9}}}}, {"png16": {"modes": {"d": {"bpp": 2.4, "files": 9}}}}, None]
    mean = (2.4 * (24 - 8.76) + 1.1 * 8.76) / 24
    assert storage.stills_backlog_gb(s, seen) == pytest.approx(720 * mean * px / GB * 25)
    # only at night without continuous capture; nothing without save_frames
    assert storage.stills_backlog_gb({**s, "continuous": False}, seen) == pytest.approx(720 * 1.1 * px / GB * 14.26)
    assert storage.stills_backlog_gb({**s, "save_frames": False}, seen) == 0
    # an 8-bit type: the mode on disk stands in for the other
    jpg = [{"jpg": {"modes": {"x": {"bpp": 0.1, "files": 9}}}}]
    assert storage.stills_backlog_gb({**s, "frame_stack": 1}, jpg) == pytest.approx(720 * 0.1 * px / GB * 25)
    # in both the quota and the reserve: no more than either holds
    assert storage.stills_twice_gb(s, 64.0) == 64.0
    assert storage.stills_twice_gb({**s, "extra_gb": 6}, 64.0) == 9.0
    assert storage.stills_twice_gb({**s, "quotas": {"continuous_capture_quota": 30}}, 64.0) == 30.0
    assert storage.stills_twice_gb({**s, "quota_on": False}, 64.0) == 0.0
