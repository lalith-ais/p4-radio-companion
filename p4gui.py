#!/usr/bin/env python3
"""
P4 Radio configurator: a page in your web browser for setting up the radio's
USB stick.  Choose the stick, arrange the stations and their logos, write.

    python3 p4gui.py                 # opens the browser
    python3 p4gui.py --project DIR   # where the station list is kept (default ~/P4Radio)
    python3 p4gui.py --no-browser --port 8642

The page talks only to this program, on 127.0.0.1.  Everything about stations,
logos and the stick's files is done by p4radio.py.
"""

import argparse
import concurrent.futures as cf
import hashlib
import http.server
import json
import os
import plistlib
import re
import secrets
import shutil
import socketserver
import subprocess
import sys
import threading
import urllib.parse
import urllib.request
import webbrowser

import p4radio as P

HERE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
PAGE = os.path.join(HERE, "gui", "index.html")
APP_PORT = 47860            # the app's usual port: a second start finds the first one there
FROZEN = getattr(sys, "frozen", False)      # the packaged app (PyInstaller)
LOGO_SIZE = 304
UPLOAD_MAX = 8 * 1024 * 1024


# --------------------------------------------------------------------------
# finding sticks
# --------------------------------------------------------------------------

def _human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000


def _flag(v):
    return v in (True, 1, "1", "true")


def _volumes_linux():
    try:
        out = subprocess.run(["lsblk", "-J", "-b", "-o",
                              "NAME,PATH,SIZE,FSTYPE,LABEL,RM,HOTPLUG,MOUNTPOINT,TYPE"],
                             capture_output=True, text=True, timeout=5).stdout
        tree = json.loads(out)["blockdevices"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return []
    vols = []
    for disk in tree:
        if disk.get("type") != "disk" or not (_flag(disk.get("rm")) or _flag(disk.get("hotplug"))):
            continue
        parts = disk.get("children") or [disk]
        for p in parts:
            if not p.get("fstype") and p is not disk:
                continue
            vols.append({"dev": p.get("path") or "/dev/" + p["name"], "size": int(p.get("size") or 0),
                         "fs": p.get("fstype") or "", "label": p.get("label") or "",
                         "mount": p.get("mountpoint") or ""})
    return vols


def _volumes_mac():                                   # not yet tried on a Mac
    vols = []
    for name in sorted(os.listdir("/Volumes")):
        mnt = os.path.join("/Volumes", name)
        if os.path.realpath(mnt) == "/":
            continue
        try:
            info = plistlib.loads(subprocess.run(["diskutil", "info", "-plist", mnt],
                                                 capture_output=True, timeout=5).stdout)
        except Exception:
            continue
        if not (info.get("Removable") or info.get("RemovableMedia") or info.get("Ejectable")):
            continue
        fs = info.get("FilesystemType", "")
        vols.append({"dev": info.get("DeviceNode", ""), "size": int(info.get("TotalSize", 0)),
                     "fs": "vfat" if fs == "msdos" else fs, "label": name, "mount": mnt})
    return vols


def _volumes_windows():                               # not yet tried on Windows
    import ctypes
    k32 = ctypes.windll.kernel32
    vols = []
    mask = k32.GetLogicalDrives()
    for i in range(26):
        if not mask & (1 << i):
            continue
        root = f"{chr(65 + i)}:\\"
        if k32.GetDriveTypeW(root) != 2:              # DRIVE_REMOVABLE
            continue
        label, fs = ctypes.create_unicode_buffer(261), ctypes.create_unicode_buffer(261)
        ok = k32.GetVolumeInformationW(root, label, 261, None, None, None, fs, 261)
        size = shutil.disk_usage(root).total if ok else 0
        vols.append({"dev": root, "size": size, "fs": "vfat" if fs.value == "FAT32" else fs.value.lower(),
                     "label": label.value, "mount": root if ok else ""})
    return vols


def list_sticks():
    if sys.platform.startswith("linux"):
        vols = _volumes_linux()
    elif sys.platform == "darwin":
        vols = _volumes_mac()
    elif sys.platform == "win32":
        vols = _volumes_windows()
    else:
        vols = []
    out = []
    for v in vols:
        s = dict(v, name=v["label"] or os.path.basename(v["mount"].rstrip("/\\")) or v["dev"],
                 size_text=_human(v["size"]), usable=False, problem="", radio=None)
        if v["fs"] not in ("vfat", "msdos"):
            s["problem"] = (f"This stick is formatted as {v['fs'] or 'unknown'}. The radio needs FAT32. "
                            "Copy anything you need off it, then reformat it as FAT32.")
        elif not v["mount"]:
            s["problem"] = "not_mounted"
        else:
            s["usable"] = True
            try:
                s["free_text"] = _human(shutil.disk_usage(v["mount"]).free)
            except OSError:
                s["free_text"] = "?"
            info = P.read_stick(v["mount"])
            s["radio"] = {"stations": len(info["stations"]), "logos": len(info["logos"]),
                          "settings": info["settings"], "wifi_ssid": info["wifi_ssid"],
                          "report": info["report"], "project": info["project"]}
        out.append(s)
    return out


def mount_stick(dev):
    if not shutil.which("udisksctl"):
        raise ValueError("open the stick in your file manager to mount it")
    r = subprocess.run(["udisksctl", "mount", "-b", dev], capture_output=True, text=True, timeout=20)
    if r.returncode != 0:
        raise ValueError(r.stderr.strip() or "could not mount the stick")


def nearby_wifi():
    """Networks this computer can see (Linux, NetworkManager) -> {current, networks}.
    band: '2.4', '5' or 'both' -- the radio's ESP32-C6 only does 2.4 GHz."""
    out = {"current": "", "networks": []}
    if not shutil.which("nmcli"):
        return out
    try:
        txt = subprocess.run(["nmcli", "-t", "-f", "ACTIVE,SSID,FREQ,SIGNAL", "dev", "wifi", "list"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return out
    nets = {}
    for ln in txt.splitlines():
        parts = re.split(r"(?<!\\):", ln)              # nmcli -t escapes ':' in values as '\:'
        if len(parts) < 4 or not parts[1]:
            continue
        active, ssid, freq, signal = parts[0], parts[1].replace("\\:", ":"), parts[2], parts[3]
        mhz = int(re.match(r"\d+", freq).group()) if re.match(r"\d+", freq) else 0
        n = nets.setdefault(ssid, {"ssid": ssid, "g24": False, "g5": False, "signal": 0})
        n["g24"] |= mhz < 3000
        n["g5"] |= mhz >= 3000
        n["signal"] = max(n["signal"], int(signal or 0))
        if active == "yes":
            out["current"] = ssid
    for n in sorted(nets.values(), key=lambda n: -n["signal"]):
        out["networks"].append({"ssid": n["ssid"], "signal": n["signal"],
                                "band": "both" if n["g24"] and n["g5"] else "2.4" if n["g24"] else "5"})
    return out


def browse(path=""):
    """Folders on this computer for the music picker -> {path, parent, dirs, songs, places}."""
    home = os.path.expanduser("~")
    path = os.path.realpath(os.path.expanduser(path or home))
    if not os.path.isdir(path):
        raise ValueError("that folder is not there")
    dirs, songs = [], 0
    try:
        names = sorted(os.listdir(path), key=str.lower)
    except OSError as e:
        raise ValueError(f"can't open that folder ({e.strerror})")
    for n in names:
        if n.startswith("."):
            continue
        full = os.path.join(path, n)
        if os.path.isdir(full):
            dirs.append({"name": n, "path": full})
        elif n.lower().endswith(P.SONGS):
            songs += 1
    places = [{"name": "Home", "path": home}]
    for name in ("Music", "Desktop", "Downloads", "Documents"):
        if os.path.isdir(os.path.join(home, name)):
            places.append({"name": name, "path": os.path.join(home, name)})
    if sys.platform == "win32":                  # other drives (D:, E: ...)
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        places += [{"name": f"{chr(65 + i)}:", "path": f"{chr(65 + i)}:\\"}
                   for i in range(26) if mask & (1 << i)]
    parent = os.path.dirname(path)
    return {"path": path, "parent": parent if parent != path else "", "dirs": dirs, "songs": songs,
            "places": places}


def tz_choices():
    """Zone names this computer knows, for the page's list."""
    try:
        import zoneinfo
        names = zoneinfo.available_timezones()
    except Exception:
        names = set()
    keep = ("Africa/", "America/", "Antarctica/", "Asia/", "Atlantic/", "Australia/", "Europe/",
            "Indian/", "Pacific/")
    return sorted(n for n in names if n.startswith(keep))


# --------------------------------------------------------------------------
# the project: station list, settings, logos on this computer
# --------------------------------------------------------------------------

class Project:
    def __init__(self, folder):
        self.dir = os.path.abspath(os.path.expanduser(folder))
        os.makedirs(self.dir, exist_ok=True)
        self.lib = os.path.join(self.dir, "library.csv")
        self.cfg_path = os.path.join(self.dir, "p4radio.json")
        self.logo_dir = os.path.join(self.dir, "logos")
        self.lock = threading.RLock()
        self.rows = P.load_lib(self.lib)
        self.cfg = P.load_cfg(self.cfg_path)
        self.next_id = 1
        for r in self.rows:
            self._give_id(r)
        self._logo_cache = {}
        self.testing = set()                     # ids being tested now
        # WiFi for the next write: kept in memory only, never in a file on this computer.
        self.wifi = {"mode": "keep", "ssid": "", "password": ""}
        self._pool = cf.ThreadPoolExecutor(6)

    # -- testing --------------------------------------------------------

    def test(self, ids, seconds=8.0):
        """Starts testing the stations in the background; the page polls the state."""
        with self.lock:
            todo = [(r["id"], r["url"]) for r in self.rows if r["id"] in ids and r["id"] not in self.testing]
            self.testing.update(rid for rid, _ in todo)
        for rid, url in todo:
            self._pool.submit(self._test_one, rid, url, seconds)
        return len(todo)

    def _test_one(self, rid, url, seconds):
        try:
            res = P.probe(url, seconds)
        except Exception as e:                   # probe() catches its own; belt and braces
            res = dict(status="FAIL", notes=[f"{type(e).__name__}: {e}"])
        with self.lock:
            self.testing.discard(rid)
            try:
                r = self.row(rid)
            except ValueError:
                return                           # removed while it was being tested
            if r["url"] != url:
                return                           # address changed meanwhile
            P.apply_probe(r, res, fill_name=False)   # an empty name stays empty: the radio uses the stream's
            r["_title"] = res.get("title", "")
            self.save()

    def add_from(self, items, test=True):
        """Adds [{name, url, logo_url?, genre?, country?}] -> (ids added, [problems])."""
        added, problems, logos = [], [], []
        with self.lock:
            for it in items:
                try:
                    url = P.fw_url(it.get("url", ""))
                except ValueError as e:
                    problems.append(f"{it.get('name') or it.get('url')}: {e}")
                    continue
                if P.find_url(self.rows, url):
                    problems.append(f"{it.get('name') or url}: already in the list")
                    continue
                r = P.new_row(P.fw_name(it.get("name", ""))[0], url,
                              genre=(it.get("genre") or "")[:40], country=it.get("country") or "")
                self._give_id(r)
                self.rows.append(r)
                added.append(r["id"])
                if it.get("logo_url"):
                    logos.append((r["id"], it["logo_url"]))
            self.save()
        for rid, logo_url in logos:              # favicons arrive in the background
            self._pool.submit(self._fetch_logo, rid, logo_url)
        if test and added:
            self.test(set(added))
        return added, problems

    def _fetch_logo(self, rid, url):
        try:
            self.set_logo(rid, fetch_picture(url))
        except Exception:
            pass                                 # no usable favicon: the radio shows initials

    def _give_id(self, r):
        r["id"] = self.next_id
        self.next_id += 1

    def save(self):
        P.save_lib(self.lib, self.rows)
        P.save_cfg(self.cfg_path, self.cfg)

    def row(self, rid):
        for r in self.rows:
            if r["id"] == rid:
                return r
        raise ValueError("that station is no longer in the list")

    def on_radio(self):
        """The rows written to the stick, in order."""
        return [r for r in self.rows if r["keep"].lower().startswith("y")]

    def view(self):
        n = 0
        rows = []
        for r in self.rows:
            on = r["keep"].lower().startswith("y")
            n += on
            rows.append({"id": r["id"], "name": r["name"], "url": r["url"], "on": on,
                         "number": n if on else None, "status": r["status"], "codec": r["codec"],
                         "kbps": r["kbps"], "icy_name": r["icy_name"], "notes": r["notes"],
                         "rate": r["rate"], "ch": r["ch"], "speed": r["speed"], "tested": r["tested"],
                         "title": r.get("_title", ""), "genre": r["genre"], "country": r["country"],
                         "testing": r["id"] in self.testing,
                         "logo": bool(r["logo"]),
                         "logo_v": hashlib.sha1(r["logo"].encode()).hexdigest()[:8] if r["logo"] else ""})
        w = self.wifi
        splash = self.cfg.get("splash") or ""
        return {"project": self.dir, "rows": rows, "settings": self.cfg.get("settings", {}),
                "splash": hashlib.sha1(splash.encode()).hexdigest()[:8] if splash else "",
                "wifi": {"mode": w["mode"], "ssid": w["ssid"], "has_password": bool(w["password"])},
                "limits": {"name": P.FW_NAME_MAX, "name_warn": P.NAME_WARN,
                           "stations": P.FW_STATIONS_MAX}}

    # -- edits ----------------------------------------------------------

    def set_rows(self, items):
        """items: the whole list in its new order, [{id, name, on}] (id None = keep out)."""
        with self.lock:
            new = []
            for it in items:
                r = self.row(int(it["id"]))
                if "name" in it:
                    name, _ = P.fw_name(str(it["name"]))
                    r["name"] = name
                if "on" in it:
                    r["keep"] = "y" if it["on"] else "n"
                new.append(r)
            self.rows = new
            self.save()

    def add(self, name, url, **more):
        added, problems = self.add_from([dict(more, name=name, url=url)])
        if not added:
            raise ValueError(problems[0].split(": ", 1)[1] if problems else "not added")
        return added[0]

    def update(self, rid, name=None, url=None):
        with self.lock:
            r = self.row(rid)
            if name is not None:
                r["name"] = P.fw_name(name)[0]
            if url is not None and url.strip() != r["url"]:
                url = P.fw_url(url)
                if P.find_url(self.rows, url):
                    raise ValueError("another station already has that address")
                r["url"] = url
                for k in ("status", "codec", "kbps", "rate", "ch", "tls", "final_url",
                          "icy_name", "connect_ms", "speed", "tested"):
                    r[k] = ""
            self.save()

    def remove(self, rid):
        with self.lock:
            self.rows = [r for r in self.rows if r["id"] != rid]
            self.save()

    def set_logo(self, rid, data):
        if len(data) > UPLOAD_MAX:
            raise ValueError("that picture is too big (over 8 MB)")
        path = P.store_logo(data, self.logo_dir)
        try:
            self.render(path)
        except Exception as e:
            raise ValueError(f"that file is not a picture this program can use ({e})")
        with self.lock:
            self.row(rid)["logo"] = path
            self.save()

    def clear_logo(self, rid):
        with self.lock:
            self.row(rid)["logo"] = ""
            self.save()

    def load_stick(self, mount):
        with self.lock:
            self.rows, info, added = P.import_stick(mount, [], self.logo_dir, replace=True)
            for r in self.rows:
                self._give_id(r)
            if info["settings"]:
                self.cfg["settings"] = info["settings"]
            if info["splash"]:
                try:
                    with open(info["splash"], "rb") as f:
                        P.keep_splash(self.cfg, f.read(), self.logo_dir)
                except (OSError, ValueError):
                    pass                         # damaged: the stick's file is left as it is
            self.save()
            return added

    def set_splash(self, data):
        """The start-up picture; b"" takes it away (from the stick too)."""
        if len(data) > UPLOAD_MAX:
            raise ValueError("that picture is too big (over 8 MB)")
        with self.lock:
            if data:
                P.keep_splash(self.cfg, data, self.logo_dir)
            else:
                self.cfg["splash"] = ""
            self.save()

    def music_sources(self):
        return [dict(zip(("path", "dest"), P.music_source(x))) for x in self.cfg.get("music_sources", [])]

    def set_music_sources(self, sources):
        """[{path, dest}] -- dest is the folder in music/ on the stick ('' = music/ itself)."""
        clean, seen = [], set()
        for src in sources:
            path, dest = P.music_source(src if isinstance(src, dict) else str(src))
            path = os.path.realpath(path)
            if path not in seen:
                seen.add(path)
                clean.append({"path": path, "dest": dest})
        with self.lock:
            self.cfg["music_sources"] = clean
            self.save()

    def set_wifi(self, mode, ssid="", password=""):
        if mode not in ("keep", "set", "remove"):
            raise ValueError("unknown WiFi choice")
        if mode == "set":
            P.wifi_text(ssid, password)          # raises ValueError with a plain reason
        with self.lock:
            self.wifi = {"mode": mode, "ssid": ssid if mode == "set" else self.wifi["ssid"],
                         "password": password if mode == "set" else ""}

    def set_settings(self, tz_name=None, eq=None, brightness=None, timezone=None,
                     name=None, jellyfin=None, fm_deemphasis=None):
        """None = leave the radio's own value (the line is left out of config.txt).
        tz_name is a zone such as Europe/London; timezone a POSIX string as read
        from a stick (kept as it is when no zone name is known for it)."""
        new = {}
        if tz_name:
            new["timezone"] = P.tz_posix(tz_name)
            new["tz_name"] = tz_name
        elif timezone:
            new["timezone"] = timezone
        if eq:
            new["eq"] = eq
        if brightness not in (None, ""):
            new["brightness"] = int(brightness)
        old = self.cfg.get("settings", {})
        for key, value in (("name", str(name or "").strip()), ("jellyfin", str(jellyfin or "").strip()),
                           ("fm_deemphasis", int(fm_deemphasis) if fm_deemphasis else "")):
            if value or key in old:              # emptied here: "" takes the line off the stick;
                new[key] = value                 # never set here: a line on the stick is left alone
        P.config_text(new)                       # raises ValueError with a plain reason
        with self.lock:
            self.cfg["settings"] = new
            self.save()

    # -- logos ----------------------------------------------------------

    def bg(self):
        c = self.cfg.get("bg", "#000000")
        return tuple(int(c.lstrip("#")[k:k + 2], 16) for k in (0, 2, 4))

    def render(self, src, size=LOGO_SIZE, bg=None):
        """render_logo with a cache (keyed on the file's time and size)."""
        try:
            st = os.stat(src)
            key = (src, st.st_mtime_ns, st.st_size, size, bg or self.bg())
        except OSError:
            key = (src, 0, 0, size, bg or self.bg())
        hit = self._logo_cache.get(key)
        if hit is None:
            hit = P.render_logo(src, size, bg or self.bg())
            self._logo_cache[key] = hit
        return hit


def fetch_picture(url):
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("the picture's address must start with http:// or https://")
    req = urllib.request.Request(url, headers={"User-Agent": P.UA})
    try:
        with urllib.request.urlopen(req, timeout=15, context=P.tls_context()) as r:
            data = r.read(UPLOAD_MAX + 1)
    except Exception as e:
        raise ValueError(f"could not download the picture ({e})")
    return data


# --------------------------------------------------------------------------
# finding stations (radio-browser.info)
# --------------------------------------------------------------------------

SEARCH_PAGE = 60
RADIO_CODECS = ("MP3", "AAC", "AAC+", "UNKNOWN", "")


def search(project, name="", tag="", country="", offset=0):
    params = dict(name=name.strip(), tag=tag.strip().lower(), countrycode=country,
                  hidebroken="true", order="clickcount", reverse="true",
                  limit=SEARCH_PAGE, offset=int(offset or 0))
    res = P.rb_search(params)
    with project.lock:
        have = {r["url"] for r in project.rows}
    out, skipped = [], 0
    for st in res:
        codec = (st.get("codec") or "").upper()
        url = (st.get("url") or st.get("url_resolved") or "").strip()
        if st.get("hls") in (1, "1", True) or codec not in RADIO_CODECS or \
                not url.lower().startswith(("http://", "https://")):
            skipped += 1                          # HLS, Ogg/Opus, FLAC ...: the radio can't play them
            continue
        try:
            in_list = P.fw_url(url) in have
        except ValueError:
            skipped += 1
            continue
        out.append({"name": (st.get("name") or "").strip(), "url": url,
                    "codec": "" if codec == "UNKNOWN" else codec, "kbps": st.get("bitrate") or 0,
                    "country": st.get("countrycode") or "", "tags": st.get("tags") or "",
                    "favicon": st.get("favicon") or "", "in_list": in_list})
    return {"results": out, "skipped": skipped, "more": len(res) == SEARCH_PAGE,
            "next": int(offset or 0) + len(res)}


# --------------------------------------------------------------------------
# writing the stick (in the background, the page polls)
# --------------------------------------------------------------------------

class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.state = "idle"
        self.log, self.result, self.error, self.kind = [], None, "", ""
        self.progress = None                     # {done, total, now}
        self.cancel = False

    def snapshot(self):
        with self.lock:
            return {"state": self.state, "log": list(self.log), "result": self.result,
                    "error": self.error, "kind": self.kind, "progress": self.progress}

    def set_progress(self, done, total, now):
        with self.lock:
            self.progress = {"done": done, "total": total, "now": now}

    def say(self, line):
        with self.lock:
            self.log.append(line)

    def start(self, kind, fn):
        with self.lock:
            if self.state == "running":
                raise ValueError("the stick is already being written")
            self.state, self.log, self.result, self.error, self.kind = "running", [], None, "", kind
            self.progress, self.cancel = None, False

        def run():
            try:
                res = fn(self.say)
                with self.lock:
                    self.result, self.state = res, "done"
            except SystemExit as e:
                with self.lock:
                    self.error, self.state = str(e), "error"
            except Exception as e:
                with self.lock:
                    self.error, self.state = f"{type(e).__name__}: {e}", "error"
        threading.Thread(target=run, daemon=True).start()


def write_plan(project, mount):
    """Which stations now on the stick a write would take off the radio."""
    info = P.read_stick(mount)
    with project.lock:
        urls = set()
        for r in project.on_radio()[:P.FW_STATIONS_MAX]:
            try:
                urls.add(P.fw_url(r["url"]))
            except ValueError:
                pass
    drop = [{"name": n, "url": u} for n, u in info["stations"] if u not in urls]
    return {"stick_stations": len(info["stations"]), "drop": drop}


def write_job(project, mount, dry_run, allow_folder=False):
    def fn(say):
        if not allow_folder:
            ok = [s for s in list_sticks() if s["usable"] and os.path.realpath(s["mount"]) ==
                  os.path.realpath(mount)]
            if not ok:
                raise SystemExit("that stick is no longer there; plug it in again and choose it")
        P.check_stick(mount, force=allow_folder)
        with project.lock:
            rows = [dict(r) for r in project.on_radio()]
            settings = dict(project.cfg.get("settings", {}))
            splash = P.load_splash(project.cfg)
            w = dict(project.wifi)
        if not rows:
            raise SystemExit("no stations are switched on for the radio")
        say(f"preparing {sum(1 for r in rows if r['logo'])} logos")
        logos = P.write_logos(rows, LOGO_SIZE, "#000000", log=say,
                              render=lambda src, size, bg: project.render(src, size))
        say("writing" if not dry_run else "comparing with the stick")
        res = P.write_stick(mount, rows, settings=settings, logos=logos, splash=splash,
                            wifi=(w["ssid"], w["password"]) if w["mode"] == "set" else None,
                            wifi_remove=w["mode"] == "remove",
                            project=() if dry_run else (project.lib, project.cfg_path),
                            dry_run=dry_run, log=say)
        return res
    return fn


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

class App:
    def __init__(self, project, allow_folder=False):
        self.project = project
        self.token = secrets.token_urlsafe(16)
        self.job = Job()
        self.music_job = Job()
        self.dab_job = Job()
        self.allow_folder = allow_folder         # tests: a plain folder may stand in for a stick
        self.port = None
        self.countries = None
        self.preview_errors = {}                 # url -> why the last preview failed


class Handler(http.server.BaseHTTPRequestHandler):
    app: App = None
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # -- plumbing -------------------------------------------------------

    def _send(self, code, body, ctype="application/json", extra=()):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        host = self.headers.get("Host", "")
        return host in (f"127.0.0.1:{self.app.port}", f"localhost:{self.app.port}")

    def _token_ok(self):
        return secrets.compare_digest(self.headers.get("X-Token", ""), self.app.token)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > UPLOAD_MAX + 1024:
            raise ValueError("too much data")
        return self.rfile.read(n) if n else b""

    def _json(self):
        b = self._body()
        return json.loads(b) if b else {}

    def _route(self, method):
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        path = u.path
        try:
            if method == "GET" and path == "/":
                with open(PAGE, "rb") as f:
                    page = f.read().replace(b"__TOKEN__", self.app.token.encode())
                return self._send(200, page, "text/html; charset=utf-8")
            if method == "GET" and path.startswith("/logo/"):
                return self._logo(int(path.rsplit("/", 1)[1]))
            if method == "GET" and path == "/splash":
                data = P.load_splash(self.app.project.cfg)
                return self._send(200 if data else 404, data or b"", "image/jpeg")
            if method == "GET" and path == "/dablogo":
                if not secrets.compare_digest(q.get("t", ""), self.app.token):
                    return self._send(403, {"error": "forbidden"})
                return self._dab_logo(q.get("mount", ""), q.get("sid", ""))
            if method == "GET" and path == "/preview":
                if not secrets.compare_digest(q.get("t", ""), self.app.token):
                    return self._send(403, {"error": "forbidden"})
                return self._preview(q.get("url", ""))
            if not path.startswith("/api/") or not self._token_ok():
                return self._send(404 if not path.startswith("/api/") else 403, {"error": "not found"})
            fn = getattr(self, f"api_{method.lower()}_{path[5:].replace('/', '_')}", None)
            if fn is None:
                return self._send(404, {"error": "not found"})
            return self._send(200, fn(q))
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except SystemExit as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            return self._send(500, {"error": f"{type(e).__name__}: {e}"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def _logo(self, rid):
        pr = self.app.project
        try:
            with pr.lock:
                src = pr.row(rid)["logo"]
            data = pr.render(src) if src else None
        except Exception:
            data = None
        if data is None:
            return self._send(404, b"", "image/jpeg")
        self._send(200, data, "image/jpeg", [("Cache-Control", "max-age=3600")])

    def _dab_logo(self, mount, sid):
        try:
            mount = self._check_mount(mount)
            if not re.fullmatch(r"[0-9a-f]{4}", sid):
                raise ValueError("bad SId")
            with open(os.path.join(P.dab_dir(mount), sid + ".jpg"), "rb") as f:
                data = f.read()
        except (OSError, ValueError):
            return self._send(404, b"", "image/jpeg")
        self._send(200, data, "image/jpeg")

    def _preview(self, url):
        """Plays a station in the browser through this program, reaching it the
        way the radio does, and only if the radio could play it."""
        errs = self.app.preview_errors
        errs.pop(url, None)
        sock = None
        try:
            sock, code, hdrs, rest, cms, tls, cur = P.open_stream(url, 10, icy=False)
            first = P._read_some(sock, rest, 32 * 1024, timeout=8)
            h = P.sniff(first)
            if not h:
                raise P.ProbeError("no audio" if not first else "unrecognised stream")
            if h["codec"] not in ("MP3", "AAC"):
                raise P.ProbeError(f"{h['codec']} not supported (MP3/AAC only)")
        except Exception as e:
            if sock:
                sock.close()
            if len(errs) > 200:
                errs.clear()
            errs[url] = str(e)
            return self._send(502, {"error": str(e)})
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg" if h["codec"] == "MP3" else "audio/aac")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            self.wfile.write(first)
            sock.settimeout(20)
            while True:
                chunk = sock.recv(16384)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except OSError:
            pass                                 # the page stopped playing, or the station dropped
        finally:
            sock.close()

    # -- API ------------------------------------------------------------

    def api_get_state(self, q):
        return self.app.project.view()

    def api_get_sticks(self, q):
        return {"sticks": list_sticks()}

    def api_post_sticks_mount(self, q):
        mount_stick(self._json()["dev"])
        return {"sticks": list_sticks()}

    def _check_mount(self, mount):
        if self.app.allow_folder:
            return mount
        for s in list_sticks():
            if s["usable"] and s["mount"] == mount:
                return mount
        raise ValueError("that stick is no longer there")

    def api_post_stick_load(self, q):
        mount = self._check_mount(self._json()["mount"])
        added = self.app.project.load_stick(mount)
        return dict(self.app.project.view(), loaded=added)

    def api_post_rows(self, q):
        self.app.project.set_rows(self._json()["rows"])
        return self.app.project.view()

    def api_post_rows_add(self, q):
        b = self._json()
        rid = self.app.project.add(b.get("name", ""), b.get("url", ""),
                                   logo_url=b.get("logo_url"), genre=b.get("genre"),
                                   country=b.get("country"))
        return dict(self.app.project.view(), added=rid)

    def api_post_playlist(self, q):
        text = self._body().decode("utf-8", "replace")
        entries = P.playlist_entries(text)
        if not entries:
            raise ValueError("no station addresses found in that file")
        added, problems = self.app.project.add_from([{"name": n, "url": u} for n, u in entries])
        return dict(self.app.project.view(), added=len(added), problems=problems)

    def api_post_test(self, q):
        b = self._json()
        pr = self.app.project
        with pr.lock:
            ids = {r["id"] for r in pr.rows} if b.get("all") else {int(i) for i in b.get("ids", [])}
        return dict(pr.view(), started=pr.test(ids))

    def api_get_search(self, q):
        return search(self.app.project, q.get("name", ""), q.get("tag", ""), q.get("country", ""),
                      q.get("offset", 0))

    def api_get_countries(self, q):
        if self.app.countries is None:
            self.app.countries = [{"code": c, "name": n, "count": k} for c, n, k in P.rb_countries()]
        return {"countries": self.app.countries}

    def api_get_fs(self, q):
        return browse(q.get("path", ""))

    def api_get_music(self, q):
        mount = self._check_mount(q["mount"])
        have = P.music_summary(mount)
        try:
            have["free"] = shutil.disk_usage(mount).free
        except OSError:
            have["free"] = 0
        have["sources"] = self.app.project.music_sources()
        return have

    def api_post_music_sources(self, q):
        self.app.project.set_music_sources(self._json().get("sources", []))
        return {"sources": self.app.project.music_sources()}

    def api_post_music_plan(self, q):
        mount = self._check_mount(self._json()["mount"])
        sources = self.app.project.music_sources()
        if not sources:
            raise ValueError("choose a folder of music first")
        plan = P.music_plan(sources, mount)
        count = {}
        for i in plan["items"]:
            count[i["action"]] = count.get(i["action"], 0) + 1
        return {"count": count, "bytes": plan["bytes"], "free": plan["free"], "fits": plan["fits"],
                "elsewhere": plan["elsewhere"],
                "left_out": plan["left_out"], "warnings": plan["warnings"],
                "renamed": [[os.path.basename(a), b] for a, b in plan["renamed"][:50]],
                "renamed_total": len(plan["renamed"]),
                "skipped": [[os.path.basename(a), b] for a, b in plan["skipped"][:50]],
                "skipped_total": len(plan["skipped"])}

    def api_post_music_copy(self, q):
        mount = self._check_mount(self._json()["mount"])
        sources = self.app.project.music_sources()
        if not sources:
            raise ValueError("choose a folder of music first")
        job = self.app.music_job

        def fn(say):
            say("looking at the music")
            plan = P.music_plan(sources, mount)
            return P.music_copy(plan, mount, job.set_progress, lambda: job.cancel)
        job.start("music", fn)
        return job.snapshot()

    def api_get_music_job(self, q):
        return self.app.music_job.snapshot()

    def api_post_music_cancel(self, q):
        self.app.music_job.cancel = True
        return self.app.music_job.snapshot()

    def api_post_music_remove(self, q):
        b = self._json()
        mount = self._check_mount(b["mount"])
        if self.app.music_job.state == "running":
            raise ValueError("wait for the copy to finish")
        P.music_remove(mount, b.get("name", ""))
        return self.api_get_music({"mount": mount})

    # -- DAB logos (radio/dab/ on the stick) ----------------------------

    def api_get_dab(self, q):
        mount = self._check_mount(q["mount"])
        return dict(P.dab_view(mount), ecc=self.app.project.cfg.get("dab_ecc", "E1"))

    def api_post_dab_lookup(self, q):
        b = self._json()
        mount = self._check_mount(b["mount"])
        ecc = str(b.get("ecc") or "E1").strip().upper().removeprefix("0X")
        if not re.fullmatch(r"[0-9A-F]{2}", ecc):
            raise ValueError("the country code is two letters or digits, such as E1 for the UK")
        pr = self.app.project
        with pr.lock:
            pr.cfg["dab_ecc"] = ecc
            pr.save()
        job = self.app.dab_job

        def fn(say):
            return P.dab_lookup(mount, ecc, bool(b.get("refresh")), log=say,
                                progress=job.set_progress, cancelled=lambda: job.cancel)
        job.start("dab", fn)
        return job.snapshot()

    def api_get_dab_job(self, q):
        return self.app.dab_job.snapshot()

    def api_post_dab_cancel(self, q):
        self.app.dab_job.cancel = True
        return self.app.dab_job.snapshot()

    def _dab_idle(self):
        if self.app.dab_job.state == "running":
            raise ValueError("wait until the lookup has finished")

    def _dab_own(self, mount, sid, data):
        if not re.fullmatch(r"[0-9a-fA-F]{4}", sid or ""):
            raise ValueError("bad SId")
        if len(data) > UPLOAD_MAX:
            raise ValueError("that picture is too big (over 8 MB)")
        try:
            P.render_logo_data(data, P.DAB_SIZE, "#000000")
        except Exception as e:
            raise ValueError(f"that file is not a picture this program can use ({e})")
        P.dab_set_manual(mount, sid, data)
        return P.dab_view(mount)

    def api_post_dab_upload(self, q):
        mount = self._check_mount(q["mount"])
        self._dab_idle()
        return self._dab_own(mount, q.get("sid"), self._body())

    def api_post_dab_url(self, q):
        b = self._json()
        mount = self._check_mount(b["mount"])
        self._dab_idle()
        return self._dab_own(mount, b.get("sid"), fetch_picture(b.get("url", "").strip()))

    def api_post_dab_clear(self, q):
        b = self._json()
        mount = self._check_mount(b["mount"])
        self._dab_idle()
        if not re.fullmatch(r"[0-9a-fA-F]{4}", b.get("sid") or ""):
            raise ValueError("bad SId")
        P.dab_clear(mount, b["sid"])
        return P.dab_view(mount)

    def api_post_wifi(self, q):
        b = self._json()
        self.app.project.set_wifi(b.get("mode", "keep"), b.get("ssid", ""), b.get("password", ""))
        return self.app.project.view()

    def api_get_wifi_nearby(self, q):
        return nearby_wifi()

    def api_post_settings(self, q):
        b = self._json()
        self.app.project.set_settings(b.get("tz_name"), b.get("eq"), b.get("brightness"), b.get("timezone"),
                                      b.get("name"), b.get("jellyfin"), b.get("fm_deemphasis"))
        return self.app.project.view()

    def api_get_timezones(self, q):
        return {"zones": tz_choices()}

    def api_get_tz(self, q):
        return {"posix": P.tz_posix(q.get("name", ""))}

    def api_get_preview_error(self, q):
        return {"error": self.app.preview_errors.get(q.get("url", ""), "")}

    def api_post_rows_update(self, q):
        b = self._json()
        self.app.project.update(int(b["id"]), b.get("name"), b.get("url"))
        return self.app.project.view()

    def api_post_rows_remove(self, q):
        self.app.project.remove(int(self._json()["id"]))
        return self.app.project.view()

    def api_post_splash_upload(self, q):
        data = self._body()
        if not data:
            raise ValueError("that file is empty")
        self.app.project.set_splash(data)
        return self.app.project.view()

    def api_post_splash_clear(self, q):
        self.app.project.set_splash(b"")
        return self.app.project.view()

    def api_post_logo_upload(self, q):
        self.app.project.set_logo(int(q["id"]), self._body())
        return self.app.project.view()

    def api_post_logo_url(self, q):
        b = self._json()
        self.app.project.set_logo(int(b["id"]), fetch_picture(b.get("url", "").strip()))
        return self.app.project.view()

    def api_post_logo_clear(self, q):
        self.app.project.clear_logo(int(self._json()["id"]))
        return self.app.project.view()

    def api_get_plan(self, q):
        return write_plan(self.app.project, self._check_mount(q["mount"]))

    def api_post_write(self, q):
        b = self._json()
        mount = self._check_mount(b["mount"])
        dry = bool(b.get("dry_run"))
        if not dry and not b.get("allow_drop"):
            drop = write_plan(self.app.project, mount)["drop"]
            if drop:
                raise ValueError(f"writing would remove {len(drop)} station(s) from the radio; "
                                 "confirm that first")
        self.app.job.start("check" if dry else "write",
                           write_job(self.app.project, mount, dry, self.app.allow_folder))
        return self.app.job.snapshot()

    def api_get_job(self, q):
        return self.app.job.snapshot()

    def api_post_eject(self, q):
        mount = self._check_mount(self._json()["mount"])
        if (self.app.music_job.state == "running" or self.app.job.state == "running"
                or self.app.dab_job.state == "running"):
            raise ValueError("wait until the copying has finished")
        return {"message": P.eject(mount)}


class Server(http.server.ThreadingHTTPServer):
    def server_bind(self):
        # HTTPServer.server_bind() looks up this computer's network name
        # (socket.getfqdn), which can hang for many seconds on some Macs before
        # the port accepts anything.  The name is never used here.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


def make_server(project_dir, port=0, allow_folder=False):
    app = App(Project(project_dir), allow_folder)
    handler = type("H", (Handler,), {"app": app})
    httpd = Server(("127.0.0.1", port), handler)
    app.port = httpd.server_address[1]
    return app, httpd


def already_running(port=APP_PORT):
    """True if this program is already serving its page on port."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as r:
            return b"<title>P4 Radio Setup</title>" in r.read(4096)
    except Exception:
        return False


def control_window(app, httpd, url):
    """A small window for the packaged app (no console): open the page again, or quit."""
    import tkinter as tk
    from tkinter import messagebox
    root = tk.Tk()
    root.title("P4 Radio Setup")
    root.resizable(False, False)
    frm = tk.Frame(root, padx=22, pady=18)
    frm.pack()
    tk.Label(frm, text="P4 Radio Setup is running", font=("TkDefaultFont", 13, "bold")).pack(anchor="w")
    tk.Label(frm, justify="left", text="The setup page is open in your web browser.\n"
             "Keep this window open while you use it.").pack(anchor="w", pady=(6, 14))
    row = tk.Frame(frm)
    row.pack(fill="x")

    def quit_():
        busy = (app.music_job.state == "running" or app.job.state == "running"
                or app.dab_job.state == "running")
        if busy and not messagebox.askyesno("P4 Radio Setup", "The stick is still being written.\n"
                                            "Quit anyway? The copy stops part-way."):
            return
        root.destroy()
    tk.Button(row, text="Open the page", command=lambda: webbrowser.open(url)).pack(side="left")
    tk.Button(row, text="Quit", command=quit_).pack(side="right")
    tk.Label(frm, text=f"Your station list is kept in {app.project.dir}", fg="gray", wraplength=340,
             justify="left").pack(anchor="w", pady=(14, 0))
    root.protocol("WM_DELETE_WINDOW", quit_)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    root.mainloop()
    httpd.shutdown()
    httpd.server_close()


def serve(project_dir, port=0, open_browser=True, allow_folder=False, ready=None):
    app, httpd = make_server(project_dir, port, allow_folder)
    url = f"http://127.0.0.1:{app.port}/"
    if ready:
        ready(app, httpd)
    print(f"P4 Radio configurator: {url}  (project {app.project.dir})", flush=True)
    print("Keep this window open while you use the page; press Ctrl+C here to stop.", flush=True)
    if open_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        httpd.server_close()


def main(argv=None):
    p = argparse.ArgumentParser(prog="p4gui", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--project", default=os.path.join("~", "P4Radio"),
                   help="folder for the station list and logos (default ~/P4Radio)")
    p.add_argument("--port", type=int, help=f"port on 127.0.0.1 (default {APP_PORT}, or any free one;"
                   " with the default a second start opens the first one's page)")
    p.add_argument("--no-browser", action="store_true", help="don't open the browser")
    p.add_argument("--window", action="store_true", help="show the small control window (the app does)")
    p.add_argument("--console", action="store_true", help="no control window, even in the app")
    a = p.parse_args(argv)
    try:
        import PIL  # noqa: F401
    except ImportError:
        raise SystemExit("Pillow is needed for the logos:  pip install pillow")
    port = a.port
    if port is None:
        if already_running(APP_PORT):            # opened twice: show the running one's page
            print(f"already running: http://127.0.0.1:{APP_PORT}/", flush=True)
            if not a.no_browser:
                webbrowser.open(f"http://127.0.0.1:{APP_PORT}/")
            return
        port = APP_PORT
    try:
        app, httpd = make_server(a.project, port)
    except OSError:                              # port taken by something else
        app, httpd = make_server(a.project, 0)
    url = f"http://127.0.0.1:{app.port}/"
    window = (FROZEN or a.window) and not a.console
    if window:
        try:
            import tkinter  # noqa: F401
        except ImportError:
            window = False
    if not a.no_browser:
        threading.Timer(0.5, webbrowser.open, (url,)).start()
    if window:
        control_window(app, httpd, url)
        return
    print(f"P4 Radio configurator: {url}  (project {app.project.dir})", flush=True)
    print("Keep this window open while you use the page; press Ctrl+C here to stop.", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
