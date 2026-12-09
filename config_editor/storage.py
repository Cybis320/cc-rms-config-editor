"""Storage planning: what the quotas hold at the operator's bitrate, and whether the
stations sharing a disk fit on it together.

The raw video budget is the operator's ``raw_video_bitrate_mbps``, never a
measurement: after a change of camera settings the video already on disk says
nothing about the next capture. Everything else mirrors
RMS.DeleteOldObservations.deleteOldObservations, which reserves, per station and
at capture start only:

    FF files      night duration x fps / 256 x width x height x 4 bytes
    raw video     capture duration x bitrate (the whole day with continuous_capture)
    frames        3 GB when save_frames is on
    extra         extra_space_gb

Quotas are enforced at capture start only, and every station checks the free
space of the shared disk as if it were alone on it. So a disk is safe when every
station can sit at its rms_data_quota and still have its reserve free:

    sum(rms_data_quota) + sum(reserve) + other data <= disk size

less the stills counted twice in it: the day of stills waiting for its timelapse is
inside continuous_capture_quota, and the reserve (3 GB + extra_space_gb) holds room
for the next day's, which only take the place of the ones the timelapse removes.

Two things RMS does not count are measured from the disk instead of assumed:

    stills        the saved frames waiting for their timelapse. With frame_stack they
                  are 16-bit PNGs whatever frame_file_type says, ~2.5x an 8-bit PNG,
                  and day (colour) frames are about twice the night's: sized per file
                  type and per mode, and a mode not on disk right now is remembered
                  from the last time it was
    other data    everything on the disk that is not in a station's data_dir (the
                  system, podsky's state, anything else): the disk's used space minus
                  the stations' trees. podsky prunes its maps by age, so what it will
                  hold once it has run that long is projected from its recent days

GB throughout are RMS's GB: 1024**3 bytes.
"""

from __future__ import annotations

import json
import math
import os
import re
import statistics
import subprocess
import threading
import time
from pathlib import Path

GB = 1024 ** 3
FRAMES_GB = 3            # RMS's fixed allowance for save_frames
SUN_ALT = -5.43          # RMS starts capture with the Sun 5:26 below the horizon
DISK_MARGIN = 0.03       # left out of the suggestion: filesystem overhead, logs, databases

STILLS_HOURS = 25        # complete hour directories of stills sampled (a day: both modes when on disk)
STILLS_MEMORY = 14 * 86400   # a mode's still size is remembered this long after its files are gone
# podsky keeps the maps of its latest days and nights and prunes the rest (its
# dayloss.KEEP_DAYS and live.KEEP_MAP_NIGHTS); the pruned days keep small records
PODSKY_KEEP = {"days": 10, "nights": 30}

QUOTAS = ("rms_data_quota", "arch_dir_quota", "bz2_files_quota", "continuous_capture_quota", "log_files_quota")


def longest_night_hours(lat: float, sun_alt: float = SUN_ALT, shortest: bool = False) -> float:
    """Hours between sunset and sunrise (Sun below ``sun_alt``) at the winter solstice
    (the summer solstice with ``shortest``)."""
    phi = math.radians(lat)
    dec = math.radians(-23.44 if (lat >= 0) != shortest else 23.44)
    cos_h = (math.sin(math.radians(sun_alt)) - math.sin(phi) * math.sin(dec)) / (math.cos(phi) * math.cos(dec))
    if cos_h >= 1:
        return 24.0      # polar night
    if cos_h <= -1:
        return 0.0
    return 24 - 2 * math.degrees(math.acos(cos_h)) / 15


def camera_bitrate_mbps(config_dir: Path, settings_path: str | None) -> float | None:
    """The encoder BitRate (kbit/s) in the station's camera_settings.json, as Mbit/s.

    Only a hint for the operator: cameras often write well above their nominal CBR.
    Resolved as ConfigReader does: the configured path, else camera_settings.json
    beside the config.
    """
    candidates = []
    if settings_path:
        p = Path(settings_path).expanduser()
        candidates.append(p if p.is_absolute() else config_dir / p)
    candidates.append(config_dir / "camera_settings.json")
    for p in candidates:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rates = []

        def walk(node):
            if isinstance(node, list):
                if len(node) >= 2 and node[-2] == "BitRate":
                    try:
                        rates.append(float(node[-1]) / 1000)
                    except (TypeError, ValueError):
                        pass
                for x in node:
                    walk(x)
            elif isinstance(node, dict):
                for x in node.values():
                    walk(x)

        walk(data)
        return max(rates) if rates else None
    return None


def disk_of(path: str) -> dict | None:
    """``{key, mount, total_gb, free_gb, reserved_gb}`` for the filesystem holding ``path``.

    ``total_gb`` is what RMS can actually fill: used + available, i.e. the size minus
    the blocks reserved for root (5% on ext4 by default — 373 GB of a 7.3 TB disk,
    which a user process such as RMS gets ENOSPC on). Free space is what RMS sees:
    f_bavail. Walks up to the nearest existing directory (a data_dir RMS has not
    created yet lives where its parent does).
    """
    p = Path(path).expanduser()
    while not p.exists():
        if p.parent == p:
            return None
        p = p.parent
    try:
        dev = p.stat().st_dev
        mount = p
        while mount.parent != mount and mount.parent.stat().st_dev == dev:
            mount = mount.parent
        st = os.statvfs(p)
    except OSError:
        return None
    reserved = (st.f_bfree - st.f_bavail) * st.f_frsize
    return {"key": dev, "mount": str(mount),
            "total_gb": (st.f_blocks * st.f_frsize - reserved) / GB, "free_gb": st.f_bavail * st.f_frsize / GB,
            "reserved_gb": reserved / GB}


def _truthy(v) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def station(tid: str, cf, config_dir: Path) -> dict:
    """One station's reserve and what its quotas hold, from its config alone."""
    def val(section, opt, default=None):
        e = cf.get(section, opt)
        return e.value if e is not None and e.value != "" else default

    lat = _num(val("System", "latitude")) or 0.0
    fps = _num(val("Capture", "fps")) or 25.0
    width = _num(val("Capture", "width")) or 1280
    height = _num(val("Capture", "height")) or 720
    continuous = _truthy(val("Capture", "continuous_capture", "false"))
    raw_video = _truthy(val("Capture", "raw_video_save", "false"))
    save_frames = _truthy(val("Capture", "save_frames", "true"))
    extra = _num(val("Capture", "extra_space_gb")) or 6.0
    mbps = _num(val("Capture", "raw_video_bitrate_mbps"))
    if mbps is not None and mbps <= 0:
        mbps = None

    night_h = longest_night_hours(lat)
    night_min_h = longest_night_hours(lat, shortest=True)
    video_h = 24.0 if continuous else night_h
    ff_gb = night_h * 3600 * fps / 256 * width * height * 4 / GB
    video_gb = video_h * 3600 * mbps * 1e6 / 8 / GB if (raw_video and mbps) else 0.0
    frames_gb = FRAMES_GB if save_frames else 0.0

    quotas = {k: _num(val("Capture", k)) for k in QUOTAS}
    quota_on = _truthy(val("Capture", "quota_management_enabled", "false")) and \
        all(v is not None for v in quotas.values())
    capt = None
    if quota_on:
        capt = quotas["rms_data_quota"] - sum(v for k, v in quotas.items() if k != "rms_data_quota")
    video_days = None
    if quota_on and video_gb:
        video_days = quotas["continuous_capture_quota"] / video_gb

    return {
        "id": tid,
        "data_dir": val("Capture", "data_dir", "~/RMS_data"),
        "continuous": continuous,
        "raw_video_save": raw_video,
        "mbps": mbps,
        "camera_mbps": camera_bitrate_mbps(config_dir, val("Capture", "camera_settings_path")) if raw_video else None,
        "needs_mbps": raw_video and not mbps,
        "night_hours": night_h,
        "night_hours_min": night_min_h,
        "save_frames": save_frames,
        "width": width, "height": height,
        "frame_stack": _num(val("Capture", "frame_stack")) or 1,
        "frame_file_type": str(val("Capture", "frame_file_type", "jpg")).strip().lower(),
        "frame_interval": _num(val("Capture", "frame_save_aligned_interval")) or 5.0,
        "jpgs_quality": _num(val("Capture", "jpgs_quality")) or 90,
        "video_hours": video_h,
        "video_gb": video_gb,
        "ff_gb": ff_gb,
        "frames_gb": frames_gb,
        "extra_gb": extra,
        "reserve_gb": ff_gb + video_gb + frames_gb + extra,
        "quota_on": quota_on,
        "quotas": quotas,
        "capt_gb": capt,
        "video_days": video_days,
        "video_days_to_keep": _num(val("Capture", "video_days_to_keep")),
    }


def _still_estimate_bpp(kind: str, quality: float, mode: str) -> float:
    """Bytes per pixel of a still nobody has measured: storage.html's stillEstimateBpp."""
    if kind == "png16":
        return 2.6 if mode == "d" else 1.1
    if kind == "png":
        return 1.0
    q = max(50, min(100, quality or 90))
    return (0.09 + (q - 90) / 10 * 0.19 if q >= 90 else 0.04 + (q - 50) / 40 * 0.05) * 1.25


def stills_backlog_gb(s: dict, measured: list[dict]) -> float:
    """GB of stills one station has waiting for its timelapse, as the Storage page counts
    them (storage.html: stillMb, storage-sim.js: stillsBacklog): the mean still of the
    worst day, from the largest p90 measured on the disk per mode (``measured``: the
    stations' ``stills``), estimated where a mode was never seen.
    """
    if not s["save_frames"]:
        return 0.0
    kind = "png16" if s["frame_stack"] > 1 else s["frame_file_type"]
    seen = {}
    for mode in ("d", "n"):
        v = [m[kind]["modes"].get(mode) or m[kind]["modes"].get("x") for m in measured if m and kind in m]
        v = [x["bpp"] for x in v if x]
        seen[mode] = max(v) if v else None

    def bpp(mode):
        other = seen["n" if mode == "d" else "d"]
        if seen[mode] is not None:
            return seen[mode]
        return other if kind != "png16" and other is not None else _still_estimate_bpp(kind, s["jpgs_quality"], mode)

    if not s["continuous"]:
        mean, hours = bpp("n"), s["night_hours"]
    else:
        d, n = bpp("d"), bpp("n")
        night = s["night_hours_min"] if d >= n else s["night_hours"]
        mean, hours = (d * (24 - night) + n * night) / 24, 24.0
    per_hour = 3600 / max(1.0, s["frame_interval"]) * mean * s["width"] * s["height"] / GB
    return per_hour * (hours + 1)


def stills_twice_gb(s: dict, backlog: float) -> float:
    """The part of a station's waiting stills that is both in its quota and in its
    reserve (storage-sim.js: stillsTwice): counted once in the disk's sum."""
    if not s["save_frames"] or not s["quota_on"]:
        return 0.0
    return max(0.0, min(backlog, FRAMES_GB + s["extra_gb"], s["quotas"]["continuous_capture_quota"]))


def plan(fleet, disk=disk_of) -> dict:
    """Per-disk groups of stations, each with its budget and, when it can be judged, a
    suggestion: one rms_data_quota for every station that makes the disk fit, with the
    difference taken from (or given to) continuous_capture_quota so the captured,
    archive, bz2 and log allowances stay as they are.
    """
    groups: dict = {}
    cache = _cache()
    jobs = {t.id: j for t, j in zip([t for t in fleet.targets if not t.shared], _jobs(fleet))}
    for t in fleet.targets:
        if t.shared:
            continue
        s = station(t.id, fleet.files[t.id], t.path.parent)
        d = disk(s["data_dir"])
        key = d["key"] if d else ("?", s["data_dir"])
        g = groups.setdefault(key, {"disk": d, "stations": [], "stills": []})
        g["stations"].append(s)
        hit = cache.get(jobs[t.id][0])
        g["stills"].append(hit["sizes"].get("stills") if _current(hit) else None)

    out = []
    for g in groups.values():
        st, d = g["stations"], g["disk"]
        judgeable = d is not None and all(s["quota_on"] and not s["needs_mbps"] for s in st)
        sum_quota = sum(s["quotas"]["rms_data_quota"] for s in st) if judgeable else None
        sum_reserve = sum(s["reserve_gb"] for s in st)
        for s in st:
            s["stills_gb"] = stills_backlog_gb(s, g["stills"])
            s["stills_twice_gb"] = stills_twice_gb(s, s["stills_gb"])
        twice = sum(s["stills_twice_gb"] for s in st)
        other = other_of(d["mount"]) if d else None
        other_gb = other["projected_gb"] if other else 0.0
        entry = {"mount": d["mount"] if d else None,
                 "other_gb": other_gb, "other": other,
                 "stills_twice_gb": twice,
                 "total_gb": d["total_gb"] if d else None,
                 "free_gb": d["free_gb"] if d else None,
                 "stations": st,
                 "judgeable": judgeable,
                 "sum_quota_gb": sum_quota,
                 "sum_reserve_gb": sum_reserve,
                 "fits": None, "suggestion": None}
        if judgeable:
            entry["fits"] = sum_quota + sum_reserve - twice + other_gb <= d["total_gb"]
            per = math.floor((d["total_gb"] * (1 - DISK_MARGIN) - sum_reserve + twice - other_gb) / len(st))
            sug = {}
            for s in st:
                cc = s["quotas"]["continuous_capture_quota"] + per - s["quotas"]["rms_data_quota"]
                sug[s["id"]] = {"rms_data_quota": per,
                                "continuous_capture_quota": math.floor(cc),
                                "video_days": (cc / s["video_gb"]) if s["video_gb"] and cc > 0 else None}
            entry["suggestion"] = {"per_station_gb": per, "margin": DISK_MARGIN,
                                   "ok": per > 0 and all(v["continuous_capture_quota"] > 0 for v in sug.values()),
                                   "stations": sug}
        out.append(entry)
    return {"disks": out}


def checks(fleet, disk=disk_of) -> list[dict]:
    """Banner warnings: disks where the stations' quotas and reserves cannot all fit."""
    out = []
    for g in plan(fleet, disk)["disks"]:
        if g["fits"] is not False:
            continue
        n = len(g["stations"])
        also = ""
        if g["other_gb"] >= 1:
            pk = (g["other"] or {}).get("podsky")
            also = ", next to %.0f GB that is not RMS's%s" % (
                g["other_gb"], " (podsky %.0f GB, growing to %.0f)" % (pk["gb"], pk["gb"] + pk["grows_gb"])
                if pk and pk["grows_gb"] >= 1 else " (podsky %.0f GB of it)" % pk["gb"] if pk and pk["gb"] >= 1 else "")
        if g["stills_twice_gb"] >= 1:
            also += ", the %.0f GB of waiting stills that both hold counted once" % g["stills_twice_gb"]
        out.append({"station": "disk %s" % g["mount"], "option": "rms_data_quota", "section": "Capture",
                    "page": "/storage",
                    "message": "the %d station%s on it may hold %.0f GB (rms_data_quota) and each reserves room for "
                               "its next capture (%.0f GB together)%s: %.0f GB on a %.0f GB disk. The quotas alone do not "
                               "make room, so RMS's free-space loop deletes the rest at capture start, from whichever "
                               "station starts first (and if the bitrate is higher than declared, the disk fills)"
                               % (n, "s" if n > 1 else "", g["sum_quota_gb"], g["sum_reserve_gb"], also,
                                  g["sum_quota_gb"] + g["sum_reserve_gb"] - g["stills_twice_gb"] + g["other_gb"],
                                  g["total_gb"])})
    return out


# --- simulator inputs ----------------------------------------------------------
#
# The Storage page simulates RMS's cleanup in the browser; the server only says
# what each station is set to and how big each kind of data is per night. Only raw
# video depends on the camera's bitrate, which the operator declares; the rest is
# measured from what is on disk (and editable on the page).

# Options the simulator reads, with ConfigReader's defaults (used when a file lacks one)
SIM_OPTIONS = {
    "raw_video_save": False, "continuous_capture": False, "save_frames": True,
    "raw_video_bitrate_mbps": None, "extra_space_gb": 6.0,
    "frame_file_type": "jpg", "frame_save_aligned_interval": 5.0, "jpgs_quality": 90, "frame_stack": 1,
    "capt_dirs_to_keep": 8, "arch_dirs_to_keep": 20, "bz2_files_to_keep": 20,
    "frame_days_to_keep": 4, "video_days_to_keep": 2, "times_days_to_keep": 8, "logdays_to_keep": 30,
    "quota_management_enabled": False, "rms_data_quota": None, "arch_dir_quota": None,
    "bz2_files_quota": None, "continuous_capture_quota": None, "log_files_quota": None,
}
SIM_SECTION = "Capture"

_SESSION_RE = re.compile(r"_(\d{8})_(\d{6})")
# Measuring walks the newest night directories; on a cold spinning disk that takes a
# minute, so it runs in the background and the results are kept across restarts.
MEASURE_CACHE = Path(os.environ.get("CONFIG_EDITOR_MEASURED") or
                     (Path.home() / ".local" / "state" / "config-editor" / "measured.json"))
MEASURE_TTL = 6 * 3600
# Bump when measure() learns a new size: older cached results lack it and would read as 0
MEASURE_VERSION = 4
_measured: dict | None = None     # "data_dir|stationID" -> {"at": epoch, "sizes": {...}}
_measuring = threading.Lock()


def _size(path: Path) -> int:
    """Bytes under ``path`` (a file or a tree); 0 when it vanishes meanwhile."""
    try:
        if path.is_file():
            return path.stat().st_size
        total = 0
        for root, _dirs, names in os.walk(path):
            for n in names:
                try:
                    total += os.lstat(os.path.join(root, n)).st_size
                except OSError:
                    pass
        return total
    except OSError:
        return 0


def _sessions(dir_path: Path, sid: str) -> list[Path]:
    """Night directories (``<ID>_YYYYMMDD_HHMMSS_...``) oldest first, as getNightDirs."""
    try:
        return sorted((p for p in dir_path.iterdir()
                       if p.is_dir() and p.name.startswith(sid + "_") and _SESSION_RE.search(p.name)),
                      key=lambda p: p.name)
    except OSError:
        return []


def _median_gb(values: list[int]) -> float | None:
    return statistics.median(values) / GB if values else None


def measure(data_dir: str, sid: str, cfg: dict) -> dict:
    """Per-night sizes of everything but raw video, from the most recent data.

    ``captured_gb`` etc. are per NIGHT (all sessions of it together); ``sessions`` is
    how many capture sessions (night directories) a night makes: every restart
    starts a new one, and the *_dirs_to_keep limits count directories, not nights.
    The newest directory is skipped: it may still be filling. None when there is
    nothing to measure.
    """
    root = Path(data_dir).expanduser()
    out: dict = {}

    capt = _sessions(root / cfg.get("captured_dir", "CapturedFiles"), sid)
    # sessions per night: directories started within the last 14 nights / nights spanned
    days = sorted({_SESSION_RE.search(p.name).group(1) for p in capt})
    recent_days = days[-14:]
    recent = [p for p in capt if _SESSION_RE.search(p.name).group(1) in recent_days]
    sessions = (len(recent) / len(recent_days)) if recent_days else None
    out["sessions"] = sessions
    per_session = _median_gb([_size(p) for p in capt[-6:-1]])
    out["captured_gb"] = per_session * sessions if per_session is not None and sessions else None

    arch_dir = root / cfg.get("archived_dir", "ArchivedFiles")
    arch = _sessions(arch_dir, sid)
    per_session = _median_gb([_size(p) for p in arch[-6:-1]])
    out["archived_gb"] = per_session * sessions if per_session is not None and sessions else None

    bz2: dict = {}
    try:
        for p in arch_dir.iterdir():
            if p.is_file() and p.name.startswith(sid + "_") and p.name.endswith(".bz2"):
                m = _SESSION_RE.search(p.name)
                if m:
                    bz2.setdefault(m.group(0), []).append(p.stat().st_size)
    except OSError:
        pass
    groups = [sum(v) for _k, v in sorted(bz2.items())][-6:-1]
    out["bz2_gb"] = _median_gb(groups) * sessions if groups and sessions else None
    out["bz2_files_per_session"] = round(statistics.median(len(v) for v in bz2.values())) if bz2 else 2

    # processed frames: <ID>_<from>_to_<to>_frames*.{tar,mp4,json} at the top of FramesFiles,
    # one set per session; frame_days_to_keep counts their distinct start dates
    frames_dir = root / cfg.get("frame_dir", "FramesFiles")
    fsets: dict = {}
    try:
        for p in frames_dir.iterdir():
            if p.is_file() and "_to_" in p.name:
                fsets.setdefault(p.name.split("_to_")[0], []).append(p.stat().st_size)
    except OSError:
        pass
    fdays: dict = {}
    for k, v in fsets.items():
        m = re.search(r"(\d{8})-\d{6}$", k)
        if m:
            fdays[m.group(1)] = fdays.get(m.group(1), 0) + sum(v)
    vals = [v for _k, v in sorted(fdays.items())][-6:-1]
    out["frames_gb"] = _median_gb(vals)

    # stills not yet in a timelapse: FramesFiles/<year>/<day>/<hour>/*.png|jpg. They pile
    # up until the daily frames step turns them into the timelapse and deletes them.
    # How many and at what resolution is the config's business; how well one compresses
    # depends on the sky, so that is measured: bytes per pixel, per file type and per
    # mode (day frames are colour, night frames grayscale: with frame_stack a day frame
    # is twice a night one), at the 90th percentile of the last day of complete hour
    # directories (the newest hour may still be filling).
    hours = []
    try:
        for year in sorted(p for p in frames_dir.iterdir() if p.is_dir()):
            for day in sorted(p for p in year.iterdir() if p.is_dir()):
                hours += sorted(p for p in day.iterdir() if p.is_dir())
    except OSError:
        pass
    out["stills"] = _stills(hours[-STILLS_HOURS - 1:-1])

    # raw video actually written: the fullest of the last day's complete hour directories
    # (VideoFiles/<year>/<day>/<hour>), as a bitrate. Only to tell the operator when the
    # declared raw_video_bitrate_mbps is below what the camera writes.
    vhours = []
    try:
        for year in sorted(p for p in (root / cfg.get("video_dir", "VideoFiles")).iterdir() if p.is_dir()):
            for day in sorted(p for p in year.iterdir() if p.is_dir()):
                vhours += sorted(p for p in day.iterdir() if p.is_dir())
    except OSError:
        pass
    rates = [_size(h) * 8 / 3600 / 1e6 for h in vhours[-STILLS_HOURS - 1:-1]]
    out["video_mbps"] = max(rates) if rates and max(rates) > 0 else None

    # frame-time archives: one per day under TimeFiles/<year>/
    times_dir = root / cfg.get("times_dir", "TimeFiles")
    tdays = []
    try:
        for year in sorted(times_dir.iterdir()):
            if year.is_dir():
                tdays += [_size(p) for p in sorted(year.iterdir())]
    except OSError:
        pass
    out["times_gb"] = _median_gb(tdays[-6:-1])

    # logs: size of the station's log dir per distinct day of log file
    log_dir = root / cfg.get("log_dir", "logs")
    ldays: dict = {}
    try:
        for p in log_dir.iterdir():
            m = re.search(r"_(\d{8})_", p.name)
            if p.is_file() and m:
                ldays[m.group(1)] = ldays.get(m.group(1), 0) + p.stat().st_size
    except OSError:
        pass
    out["logs_gb"] = _median_gb([v for _k, v in sorted(ldays.items())][-8:-1])

    return out


def _cache() -> dict:
    global _measured
    if _measured is None:
        try:
            _measured = json.loads(MEASURE_CACHE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _measured = {}
    return _measured


def _jobs(fleet) -> list[tuple[str, str, str, dict]]:
    """(cache key, data_dir, stationID, dir names) per station."""
    jobs = []
    for t in fleet.targets:
        if t.shared:
            continue
        cf = fleet.files[t.id]

        def raw(opt, section="Capture"):
            e = cf.get(section, opt)
            return e.value if e is not None and e.value != "" else None

        data_dir = raw("data_dir") or "~/RMS_data"
        sid = raw("stationID", "System") or t.id
        dirs = {k: raw(k) or d for k, d in (("captured_dir", "CapturedFiles"), ("archived_dir", "ArchivedFiles"),
                                            ("frame_dir", "FramesFiles"), ("times_dir", "TimeFiles"),
                                            ("video_dir", "VideoFiles"), ("log_dir", "logs"))}
        dirs["podsky_state_dir"] = raw("podsky_state_dir") or os.path.join("~", ".local", "state", "podsky")
        jobs.append(("%s|%s" % (data_dir, sid), data_dir, sid, dirs))
    return jobs


def _disk_key(mount) -> str:
    return "disk|%s" % mount


def other_of(mount) -> dict | None:
    """The last measured non-RMS data of the disk mounted at ``mount`` (see disk_other),
    with ``projected_gb``: other_gb plus what podsky will still gain."""
    hit = _cache().get(_disk_key(mount)) if mount else None
    if not _current(hit) or not hit.get("other"):
        return None
    o = dict(hit["other"])
    o["projected_gb"] = o["other_gb"] + ((o.get("podsky") or {}).get("grows_gb") or 0.0)
    o["at"] = hit["at"]
    return o


def _current(entry) -> bool:
    return bool(entry) and entry.get("v") == MEASURE_VERSION


def stale(fleet) -> bool:
    cache = _cache()
    now = time.time()
    return any(not _current(cache.get(k)) or now - cache[k]["at"] > MEASURE_TTL for k, *_ in _jobs(fleet))


def measuring() -> bool:
    return _measuring.locked()


def measure_all(fleet) -> None:
    """Measure every station and persist the results; one run at a time."""
    if not _measuring.acquire(blocking=False):
        return
    try:
        cache = _cache()
        by_disk: dict = {}
        for key, data_dir, sid, dirs in _jobs(fleet):
            sizes = measure(data_dir, sid, dirs)
            old = cache.get(key)
            sizes["stills"] = _remember_stills(sizes.get("stills") or {},
                                               old["sizes"].get("stills") if _current(old) else None, time.time())
            cache[key] = {"at": time.time(), "v": MEASURE_VERSION, "sizes": sizes}
            d = disk_of(data_dir)
            if d:
                g = by_disk.setdefault(d["mount"], ([], []))
                g[0].append(data_dir)
                g[1].append(dirs["podsky_state_dir"])
        # what each disk holds that is not RMS's (the stations' trees are walked by du)
        for mount, (data_dirs, podsky_dirs) in by_disk.items():
            other = disk_other(data_dirs, podsky_dirs)
            if other is not None:
                cache[_disk_key(mount)] = {"at": time.time(), "v": MEASURE_VERSION, "other": other}
        try:
            MEASURE_CACHE.parent.mkdir(parents=True, exist_ok=True)
            MEASURE_CACHE.write_text(json.dumps(cache), encoding="utf-8")
        except OSError:
            pass
    finally:
        _measuring.release()


def measure_in_background(fleet, force: bool = False) -> bool:
    """Start measuring when results are missing or old (or ``force``); True if running."""
    if (force or stale(fleet)) and not measuring():
        threading.Thread(target=measure_all, args=(fleet,), daemon=True).start()
        time.sleep(0.05)
    return measuring()


def image_size(path: Path) -> tuple[int, int] | None:
    """(width, height) from a PNG or JPEG header, without decoding the image."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(64 * 1024)
    except OSError:
        return None
    if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
        return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
    if head[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(head):
            if head[i] != 0xFF:
                i += 1
                continue
            marker = head[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            length = int.from_bytes(head[i + 2:i + 4], "big")
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):   # start of frame
                return int.from_bytes(head[i + 7:i + 9], "big"), int.from_bytes(head[i + 5:i + 7], "big")
            i += 2 + length
    return None


def _png_depth(path: Path) -> int | None:
    """Bit depth of a PNG from its header (16 for RMS's stacked frames)."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(26)
    except OSError:
        return None
    return head[24] if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) > 24 else None


def _stills(hour_dirs: list[Path]) -> dict:
    """``{type: {"bpp", "mb", "width", "height", "files", "modes"}}`` for the stills in
    ``hour_dirs``: bytes per pixel at the 90th percentile of the file sizes.

    ``type`` is what the files are, not what the config says: ``jpg``, ``png`` or
    ``png16`` (a 16-bit PNG, which is what frame_stack saves whatever frame_file_type
    is; read from one file's header per hour and mode). ``modes`` splits the type by
    capture mode, from the ``_d`` / ``_n`` the file names end with (``x`` without):
    ``{mode: {"bpp", "files"}}``.
    """
    sizes: dict = {}        # type -> mode -> [bytes]
    sample: dict = {}
    for d in hour_dirs:
        depth: dict = {}    # mode -> type of this hour's PNGs
        try:
            for p in d.iterdir():
                ext = p.suffix.lower().lstrip(".")
                ext = "jpg" if ext == "jpeg" else ext
                if ext not in ("png", "jpg") or not p.is_file():
                    continue
                mode = p.stem[-1] if p.stem[-2:] in ("_d", "_n") else "x"
                kind = ext
                if ext == "png":
                    if mode not in depth:
                        depth[mode] = "png16" if _png_depth(p) == 16 else "png"
                    kind = depth[mode]
                sizes.setdefault(kind, {}).setdefault(mode, []).append(p.stat().st_size)
                sample.setdefault(kind, p)
        except OSError:
            pass
    out = {}
    for kind, by_mode in sizes.items():
        dims = image_size(sample[kind])
        if not dims or not dims[0] or not dims[1]:
            continue
        px = dims[0] * dims[1]

        def p90(v):
            v = sorted(v)
            return v[min(len(v) - 1, int(0.9 * len(v)))]

        every = [x for v in by_mode.values() for x in v]
        out[kind] = {"bpp": p90(every) / px, "mb": p90(every) / 1024 ** 2,
                     "width": dims[0], "height": dims[1], "files": len(every),
                     "modes": {m: {"bpp": p90(v) / px, "files": len(v)} for m, v in by_mode.items()}}
    return out


def _remember_stills(new: dict, old: dict | None, now: float) -> dict:
    """``new`` with each mode stamped with when it was seen, plus the modes of ``old``
    that have no files now. The timelapse removes a mode's stills soon after the mode
    ends, so at night there are no day frames to measure: the last ones measured stand
    in for STILLS_MEMORY."""
    for kind in new.values():
        for m in kind["modes"].values():
            m["at"] = now
    for kind, was in (old or {}).items():
        for mode, m in (was.get("modes") or {}).items():
            if now - m.get("at", 0) > STILLS_MEMORY:
                continue
            have = new.setdefault(kind, {"bpp": None, "mb": None, "width": was.get("width"),
                                         "height": was.get("height"), "files": 0, "modes": {}})
            have["modes"].setdefault(mode, m)
    return new


# --- what else is on the disk ----------------------------------------------------

def tree_bytes(paths: list[str]) -> int | None:
    """Disk space the trees under ``paths`` take together, on their own filesystems,
    hard links counted once. ``du`` at idle priority: capture is running. None when it
    cannot be told."""
    paths = [p for p in paths if os.path.isdir(p)]
    if not paths:
        return 0
    cmd = ["du", "-sx", "-c", "--block-size=1", "--"] + paths
    for prefix in (["ionice", "-c3", "nice", "-n", "19"], ["nice", "-n", "19"], []):
        try:
            r = subprocess.run(prefix + cmd, capture_output=True, text=True, timeout=1800)
        except (OSError, subprocess.SubprocessError):
            continue
        lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
        if lines and lines[-1].split()[0].isdigit():      # the "total" line, even when a file vanished meanwhile
            return int(lines[-1].split()[0])
    return None


def _roots(paths: list[str]) -> list[str]:
    """``paths`` resolved, without duplicates and without those inside another."""
    real = sorted({os.path.realpath(os.path.expanduser(p)) for p in paths})
    return [p for p in real if not any(p != q and p.startswith(q.rstrip("/") + "/") for q in real)]


def podsky_state(state_dir: str, tree=tree_bytes) -> dict | None:
    """``{dir, gb, grows_gb}`` for podsky's state directory, None where there is none.

    ``grows_gb`` is what it will still gain: podsky keeps the maps of its latest
    PODSKY_KEEP days and nights, so until it has run that long (or after its days got
    bigger) the kept ones add up to more than is there now. A kept day is taken as the
    median of the last five complete ones.
    """
    root = Path(state_dir).expanduser()
    if not root.is_dir():
        return None
    total = tree([str(root)])
    if total is None:
        return None
    grows = 0.0
    for kind, keep in PODSKY_KEEP.items():
        try:
            dated = sorted(p for p in (root / kind).iterdir() if p.is_dir() and re.fullmatch(r"\d{8}", p.name))
        except OSError:
            continue
        recent = [_size(p) for p in dated[-keep:]]
        full = recent[-6:-1]                     # the newest is still filling
        if full:
            grows += max(0.0, keep * statistics.median(full) - sum(recent))
    return {"dir": str(root), "gb": total / GB, "grows_gb": grows / GB}


def disk_other(data_dirs: list[str], podsky_dirs: list[str], tree=tree_bytes) -> dict | None:
    """What the filesystem of ``data_dirs`` holds besides them: ``{other_gb, used_gb,
    rms_gb, podsky}``. ``other_gb`` is the used space minus the stations' trees: the
    system, podsky's state, whatever else lives there. RMS deletes none of it."""
    roots = [p for p in _roots(data_dirs) if os.path.isdir(p)]
    if not roots:
        return None
    try:
        st = os.statvfs(roots[0])
        dev = os.stat(roots[0]).st_dev
    except OSError:
        return None
    rms = tree(roots)
    if rms is None:
        return None
    used = (st.f_blocks - st.f_bfree) * st.f_frsize
    podsky = None
    for d in _roots(podsky_dirs):
        try:
            same = os.stat(d).st_dev == dev
        except OSError:
            continue
        # inside a data_dir it is already in the stations' trees
        if same and not any(d.startswith(r.rstrip("/") + "/") or d == r for r in roots):
            podsky = podsky_state(d, tree)
            break
    return {"other_gb": max(0.0, (used - rms) / GB), "used_gb": used / GB, "rms_gb": rms / GB, "podsky": podsky}


def _parse(value, default):
    if value is None:
        return default
    if isinstance(default, bool):
        return _truthy(value)
    if isinstance(default, str):
        return str(value).strip().lower()
    n = _num(value)
    return n if n is not None else default


def sim_inputs(fleet, disk=disk_of) -> dict:
    """Everything the Storage page needs, per disk: size, the stations on it with
    their settings (parsed, ConfigReader defaults filled in) and the last measured
    size of each kind of data per night (None until measured)."""
    cache = _cache()
    jobs = {t.id: j for t, j in zip([t for t in fleet.targets if not t.shared], _jobs(fleet))}
    groups: dict = {}
    for t in fleet.targets:
        if t.shared:
            continue
        cf = fleet.files[t.id]

        def raw(opt, section=SIM_SECTION):
            e = cf.get(section, opt)
            return e.value if e is not None and e.value != "" else None

        s = station(t.id, cf, t.path.parent)
        settings = {k: _parse(raw(k), d) for k, d in SIM_OPTIONS.items()}
        present = {k: raw(k) is not None for k in SIM_OPTIONS}
        hit = cache.get(jobs[t.id][0])
        if not _current(hit):
            hit = None        # measured by an older version: missing sizes would read as 0
        d = disk(s["data_dir"])
        key = d["key"] if d else ("?", s["data_dir"])
        g = groups.setdefault(key, {"mount": d["mount"] if d else None,
                                    "total_gb": d["total_gb"] if d else None,
                                    "free_gb": d["free_gb"] if d else None,
                                    "reserved_gb": d.get("reserved_gb", 0) if d else 0,
                                    "other": other_of(d["mount"]) if d else None, "stations": []})
        g["stations"].append({
            "id": t.id, "data_dir": s["data_dir"], "settings": settings, "present": present,
            "night_hours": s["night_hours"], "night_hours_min": s["night_hours_min"],
            "ff_gb": s["ff_gb"], "camera_mbps": s["camera_mbps"],
            "width": _num(raw("width")) or 1280, "height": _num(raw("height")) or 720,
            "measured": hit["sizes"] if hit else None, "measured_at": hit["at"] if hit else None,
        })
    return {"disks": list(groups.values()), "options": SIM_OPTIONS, "section": SIM_SECTION,
            "measuring": measuring()}
