#!/usr/bin/env python3
"""Scream P100 · Model Switcher — web UI para modelctl.sh (puerto 8090).

Reemplaza la UI de 2026-12-03: mismo backend (modelctl.sh start/stop/status),
misma función (activar/detener modelos, ver el log), con diseño nuevo y estado
en vivo: perfil del motor, RAM, GPUs y progreso de download por tarjeta.
Solo stdlib; el HTML no usa CDN (funciona sin internet).
"""

import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# Rutas del stack local, todas sobrescribibles por entorno:
#   ENGINE_DIR          carpeta del motor (modelctl.sh, run.sh)   [~/ai/engine/Scream-P100]
#   MODELCTL            path del modelctl.sh                       [$ENGINE_DIR/modelctl.sh]
#   MODELCTL_STATE_DIR  carpeta de estado/logs                     [$ENGINE_DIR/.modelctl]
#   MODELS_ROOT         carpeta donde se descubren los modelos     [~/ai/models]
#   PORT                puerto del API del motor                    [8080]
#   UI_PORT             puerto de esta web                          [8090]
#   BIND_HOST           interfaz de escucha de esta web             [127.0.0.1]
#   UI_TOKEN            clave de acceso a la web (obligatoria si
#                       BIND_HOST no es loopback)                   ["" = sin auth]
ENGINE_DIR = Path(os.environ.get("ENGINE_DIR", str(Path.home() / "ai" / "engine" / "Scream-P100")))
CTL = os.environ.get("MODELCTL", str(ENGINE_DIR / "modelctl.sh"))
STATE_DIR = Path(os.environ.get("MODELCTL_STATE_DIR", str(ENGINE_DIR / ".modelctl")))
ENGINE_HOST = os.environ.get("ENGINE_HOST", "127.0.0.1")
ENGINE_PORT = int(os.environ.get("PORT", "8080"))
UI_PORT = int(os.environ.get("UI_PORT", "8090"))
# La web escucha por defecto SOLO en loopback. Para exponerla a la LAN hay que
# definir UI_TOKEN además de BIND_HOST; sin token se niega a arrancar fuera
# de loopback (ver el guard al final del archivo).
BIND_HOST = os.environ.get("BIND_HOST", "127.0.0.1")
UI_TOKEN = os.environ.get("UI_TOKEN", "").strip()
# UI_NO_AUTH=1 permite exponer la web SIN token fuera de loopback (asunción de
# red confiable). El valor por defecto sigue siendo el seguro: sin token no hay
# forma de arrancar en una interfaz no loopback.
UI_NO_AUTH = os.environ.get("UI_NO_AUTH", "").strip().lower() in ("1", "true", "si", "yes")

# Modelo que se carga al arrancar el servicio systemd (ver boot_model.sh y el
# selector "arranque" de la UI). Se guarda en STATE_DIR/boot_model; si no existe
# el fichero o está vacío, se usa DEFAULT_BOOT.
BOOT_FILE = STATE_DIR / "boot_model"
DEFAULT_BOOT = os.environ.get("BOOT_MODEL", "edge0")

# Vista de la UI que el usuario elige en la web (menú «Vista» de la barra
# superior). Se guarda en STATE_DIR/ui_view; ausente o desconocida → tarjetas.
VIEW_FILE = STATE_DIR / "ui_view"
UI_VIEWS = ("cards", "grouped", "storage", "table", "mini")
DEFAULT_VIEW = "cards"
ENGINES_FILE = STATE_DIR / "ui_engines"

# Motores canónicos (los del repo Scream-P100 + los nuestros): id -> (etiqueta,
# modelo que ejecuta). Sale a la UI como engines_meta; la pestaña Ajustes pinta
# «etiqueta (modelos)» y las vistas agrupadas usan solo la etiqueta.
ENGINE_META = {
    "q4e":            ("q4e", "Qwen4-35B-A3B"),
    "strata-split-2": ("strata-split-2", "Qwen4-35B-A3B · Flash-Next · Edge0"),
    "ink2":           ("ink2", "Inkling 2 Mini"),
    "m5n":            ("m5n", "Mistral 5 Nano 95B"),
    "mg":             ("mg", "Muse Glimmer 1.5 30B"),
    "ds4":            ("ds4", "DeepSeek V4 / V4.1 Flash"),
    "e404":           ("404 Engine", "Qwen4-35B-A3B"),
    "mag":            ("Magnitude", "Qwen4-35B-A3B"),
    "fle":            ("FLE · Vulkan", "Llama 3.2 1B"),
}

# Descubrimiento de modelos: cualquier carpeta de ~/ai/models con model.json
# (o profile.json) aparece en la UI sin tocar código. model.json es opcional
# para strata (da nombre/chips/desc; si falta se deriva del directorio).
MODELS_ROOT = os.environ.get("MODELS_ROOT", str(Path.home() / "ai" / "models"))

# Backups desde la web (panel «Backups»):
#   BACKUP_DIR   carpeta donde se guardan los backups      [~/ops/backups/switcher-web]
#   BACKUP_KEEP  cuántos backups conservar, el más nuevo primero [5] (0 = todos)
#   STRATA_DIR   checkout de Strata que se incluye         [~/ai/strata-v0.2.9]
BACKUP_DIR = Path(os.environ.get("BACKUP_DIR",
                                 str(Path.home() / "ops" / "backups" / "switcher-web")))
BACKUP_KEEP = int(os.environ.get("BACKUP_KEEP", "5"))
STRATA_DIR = Path(os.environ.get("STRATA_DIR", str(Path.home() / "ai" / "strata-v0.2.9")))


def discover_models():
    """Escanea MODELS_ROOT y devuelve las tarjetas con sus metadatos."""
    out = []
    root = Path(MODELS_ROOT)
    if not root.exists():
        return out
    for d in sorted(root.iterdir(), key=lambda p: p.name):
        if not d.is_dir():
            continue
        meta = {}
        mf = d / "model.json"
        if mf.exists():
            try:
                meta = json.loads(mf.read_text(encoding="utf-8"))
            except Exception:
                continue  # model.json inválido: no es un modelo
        elif not (d / "profile.json").exists():
            continue  # carpeta sin descriptor ni perfil: ignorar
        st = {
            "id": meta.get("id") or d.name,
            "name": meta.get("name") or d.name,
            "engine": meta.get("engine") or "strata",
            "quant": meta.get("quant", ""),
            "desc": meta.get("desc", ""),
            "chips": meta.get("chips", []),
            "dir": str(d),
            "size_gb": float(meta.get("size_gb", 0.0)),
            "ready_paths": meta.get("ready_paths"),
            "health_url": meta.get("health_url", ""),
        }
        # Datos reales del perfil del motor (model_name, contexto) si existe.
        prof = d / "profile.json"
        if prof.exists():
            try:
                c = json.loads(prof.read_text(encoding="utf-8", errors="replace"))
                st["model_name"] = c.get("model_name", st["name"])
                for i, a in enumerate(c.get("args", [])):
                    if a == "--max-context" and i + 1 < len(c["args"]):
                        st["ctx"] = c["args"][i + 1]
            except Exception:
                pass
        out.append(st)
    return out


# --- unidad de almacenamiento de cada modelo (chip en las tarjetas) ---
_MOUNT_TTL = 30.0
_MOUNT_CACHE = {"t": 0.0, "rows": None}
_DEV_CACHE: dict = {}


def _mount_rows():
    """(punto_montaje, source, fstype) desde mountinfo; caché 30 s.
    El punto de montaje más largo gana; autofs queda detrás (lo eclipsa
    el montaje real, p.ej. cifs cuando el servidor se enciende)."""
    now = time.time()
    if _MOUNT_CACHE["rows"] is not None and now - _MOUNT_CACHE["t"] < _MOUNT_TTL:
        return _MOUNT_CACHE["rows"]
    rows = []
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as fh:
            for line in fh:
                p = line.split()
                if "-" not in p:
                    continue
                i = p.index("-")
                target = p[4].replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")
                rows.append((target, p[i + 2], p[i + 1]))
    except Exception:
        rows = []
    rows.sort(key=lambda r: (-len(r[0]), r[2] == "autofs"))
    _MOUNT_CACHE["rows"] = rows
    _MOUNT_CACHE["t"] = now
    return rows


def _disk_label(name):
    """'ST500DM002 466G HDD' leyendo /sys para sdb8 / nvme0n1p8 (con caché)."""
    if name in _DEV_CACHE:
        return _DEV_CACHE[name]
    label = ""
    try:
        base = re.sub(r"p\d+$", "", name) if name.startswith("nvme") else re.sub(r"\d+$", "", name)
        d = Path("/sys/block") / base
        model = ""
        for cand in (d / "device" / "model", d / "model"):
            if cand.exists():
                model = cand.read_text(encoding="utf-8", errors="replace").strip()
                break
        size_gb = 0.0
        sp = d / "size"
        if sp.exists():
            size_gb = int(sp.read_text()) * 512 / 1e9
        rp = d / "queue" / "rotational"
        rot = rp.read_text().strip() == "1" if rp.exists() else True
        label = " ".join(p for p in (model, f"{size_gb:.0f}G" if size_gb else "",
                                     "HDD" if rot else "SSD") if p)
    except Exception:
        label = ""
    _DEV_CACHE[name] = label
    return label


def storage_info(path):
    """Unidad que contiene `path` (resuelto con realpath):
    {dev, mount, fs, label, path}."""
    try:
        real = os.path.realpath(path)
    except Exception:
        return None
    for target, source, fstype in _mount_rows():
        if real == target or real.startswith(target.rstrip("/") + "/"):
            if fstype == "autofs":
                return {"dev": "", "mount": target, "fs": fstype,
                        "label": "autofs \u00b7 sin montar", "path": real}
            if fstype in ("cifs", "smb3", "nfs", "nfs4", "9p", "sshfs", "fusevfs"):
                dev, label = "", f"{fstype} \u00b7 {source}"
            elif source.startswith("/dev/"):
                dev = source.rsplit("/", 1)[-1]
                label = _disk_label(dev) or fstype
            else:
                dev, label = "", (source or fstype)
            return {"dev": dev, "mount": target, "fs": fstype,
                    "label": label, "path": real}
    return {"dev": "", "mount": "", "fs": "?", "label": "", "path": real}


def run_ctl(*args):
    p = subprocess.run([CTL, *args], capture_output=True, text=True, timeout=15)
    return p.returncode, (p.stdout + p.stderr).strip()


def active_id():
    _, st = run_ctl("status")
    if st.startswith("ACTIVE "):
        parts = st.split()
        if len(parts) >= 2:
            return parts[1]
    return ""


def engine_health(health_url=""):
    """GET /health del API: {ok, loaded, model} con tolerancia a variantes.
    health_url: endpoint propio del modelo activo (p.ej. /inference/v1/models de
    Magnitude, que devuelve {data:[{id}]} en vez de {loaded, model}; o el
    /v1/models de llama-server, que devuelve {models:[{name}]})."""
    url = health_url or f"http://{ENGINE_HOST}:{ENGINE_PORT}/health"
    try:
        with urllib.request.urlopen(url, timeout=2.5) as r:
            body = json.loads(r.read().decode("utf-8", errors="replace"))
        data = body.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            return {"ok": True, "loaded": True, "model": data[0].get("id")}
        models = body.get("models")
        if isinstance(models, list) and models and isinstance(models[0], dict):
            return {"ok": True, "loaded": True,
                    "model": models[0].get("name") or models[0].get("model")}
        loaded = body.get("loaded", None)
        model = body.get("model") or body.get("model_name")
        return {"ok": True, "loaded": loaded, "model": model}
    except Exception:
        return {"ok": False, "loaded": None, "model": None}


def _smi_num(s):
    """'52' -> 52.0; '[N/A]' o vacío -> None."""
    s = re.sub(r"[^0-9.]", "", s)
    return float(s) if s else None


def gpu_info():
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,name,memory.used,memory.total,utilization.gpu,power.draw,temperature.gpu",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=3,
        ).stdout.strip()
    except Exception:
        return []
    gpus = []
    for line in out.splitlines():
        f = [x.strip() for x in line.split(",")]
        if len(f) >= 7:
            try:
                raw = f[1]
                # «Tesla P100-PCIE-16GB» -> «P100» (nombre corto para la UI)
                short = re.sub(r"^Tesla\s+", "", raw).split("-")[0].strip() or raw
                gpus.append({
                    "index": int(f[0]),
                    "name": raw,
                    "short": short,
                    "used": _smi_num(f[2]),
                    "total": _smi_num(f[3]),
                    "util": _smi_num(f[4]),
                    "power": _smi_num(f[5]),
                    "temp": _smi_num(f[6]),
                })
            except (TypeError, ValueError):
                pass
    return gpus


def mem_info():
    vals = {}
    try:
        for line in open("/proc/meminfo"):
            k, v = line.split(":", 1)
            if k in ("MemTotal", "MemAvailable", "Cached"):
                vals[k] = int(v.split()[0])
    except Exception:
        return {}
    total = vals.get("MemTotal", 0) / 1048576
    avail = vals.get("MemAvailable", 0) / 1048576
    cached = vals.get("Cached", 0) / 1048576
    return {"total": round(total, 1), "used": round(total - avail, 1),
            "cached": round(cached, 1), "avail": round(avail, 1)}


def load_uptime():
    try:
        load = round(float(open("/proc/loadavg").read().split()[0]), 2)
        up = round(float(open("/proc/uptime").read().split()[0]) / 3600, 1)
        return load, up
    except Exception:
        return None, None


_CPU_PREV = {"t": None, "idle": None, "total": None}
_CPULOCK = threading.Lock()


def cpu_usage():
    """% de uso de CPU desde la llamada anterior (dife de /proc/stat).
    None en la primera lectura (no hay muestra previa)."""
    try:
        with open("/proc/stat") as fh:
            line = next(l for l in fh if l.startswith("cpu "))
        f = [int(x) for x in line.split()[1:]]
        idle = f[3] + (f[4] if len(f) > 4 else 0)  # idle + iowait
        total = sum(f)
    except Exception:
        return None
    with _CPULOCK:
        pt, pi, ptt = _CPU_PREV["t"], _CPU_PREV["idle"], _CPU_PREV["total"]
        _CPU_PREV.update(t=time.time(), idle=idle, total=total)
        if pt is None or ptt is None or total <= ptt:
            return None
        dt, di = total - ptt, idle - pi
        if dt <= 0:
            return None
        return round(max(0.0, min(100.0, (1 - di / dt) * 100)), 1)


# --- Red: enlace por defecto + throughput RX/TX ----------------------------
# Mismo patrón delta que cpu_usage(): se mide entre la lectura anterior y la
# actual. La interfaz es la de la ruta por defecto (caché ~10 s; se puede forzar
# con NET_IFACE). Bajada = RX, subida = TX, en MB/s.
_NET_PREV = {"t": None, "rx": None, "tx": None}
_NETLOCK = threading.Lock()
_NET_IFACE = {"iface": None, "ts": 0.0}


def _default_iface():
    """Interfaz de la ruta por defecto (NET_IFACE la fuerza si se define)."""
    forced = os.environ.get("NET_IFACE", "").strip()
    if forced:
        return forced
    now = time.time()
    if _NET_IFACE["iface"] and now - _NET_IFACE["ts"] < 10:
        return _NET_IFACE["iface"]
    iface = None
    try:  # ruta por defecto en /proc/net/route (Destination == 00000000)
        with open("/proc/net/route") as fh:
            next(fh, None)
            for line in fh:
                f = line.split()
                if len(f) >= 2 and f[1] == "00000000":
                    iface = f[0]
                    break
    except Exception:
        pass
    if iface is None:  # fallback: primera interfaz no-loopback en estado up
        try:
            for d in sorted(Path("/sys/class/net").iterdir()):
                if d.name == "lo":
                    continue
                try:
                    if (d / "operstate").read_text().strip() == "up":
                        iface = d.name
                        break
                except Exception:
                    pass
        except Exception:
            pass
    _NET_IFACE.update(iface=iface, ts=now)
    return iface


def net_info():
    """Enlace (iface, estado, velocidad) y throughput RX/TX en MB/s desde la
    lectura anterior. rx_mbs/tx_mbs son None la primera muestra (sin delta)."""
    iface = _default_iface()
    if not iface:
        return {"iface": None}
    out = {"iface": iface}
    try:
        out["operstate"] = (Path("/sys/class/net") / iface / "operstate").read_text().strip()
    except Exception:
        out["operstate"] = None
    try:
        sp = int((Path("/sys/class/net") / iface / "speed").read_text().strip())
        out["speed_mbps"] = sp if sp > 0 else None
    except Exception:
        out["speed_mbps"] = None
    rx = tx = None
    try:  # contadores RX/TX de esta interfaz en /proc/net/dev
        for line in open("/proc/net/dev"):
            name, sep, rest = line.partition(":")
            if sep and name.strip() == iface:
                f = rest.split()
                rx, tx = int(f[0]), int(f[8])
                break
    except Exception:
        pass
    with _NETLOCK:
        pt, prx, ptx = _NET_PREV["t"], _NET_PREV["rx"], _NET_PREV["tx"]
        _NET_PREV.update(t=time.time(), rx=rx, tx=tx)
        if None not in (pt, prx, ptx, rx, tx):
            dt = _NET_PREV["t"] - pt
            if dt > 0:
                out["rx_mbs"] = round(max(0.0, rx - prx) / dt / 1e6, 1)
                out["tx_mbs"] = round(max(0.0, tx - ptx) / dt / 1e6, 1)
            else:
                out["rx_mbs"] = out["tx_mbs"] = None
        else:
            out["rx_mbs"] = out["tx_mbs"] = None
    return out


def read_tail(model_id, lines=10):
    log_path = STATE_DIR / f"{model_id}.log"
    if not log_path.exists():
        return ""
    content = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:])


def download_progress(path):
    """GB presentes en models/*.gguf* (incluye .part en curso)."""
    total = 0.0
    d = Path(path) / "models"
    if not d.exists():
        return 0.0
    for f in d.iterdir():
        if f.name.endswith(".gguf") or f.name.endswith(".gguf.part"):
            try:
                total += f.stat().st_size / 1e9
            except OSError:
                pass
    return round(total, 1)


def model_ready(m):
    """Si model.json define ready_paths, se comprueban esas (absolutas o
    relativas al directorio). Sin ellas: el perfil strata basta."""
    d = Path(m["dir"])
    if m.get("ready_paths"):
        return all((Path(p) if p.startswith("/") else d / p).exists()
                   for p in m["ready_paths"])
    return (d / "profile.json").exists()


# --- Tiempos de carga por modelo -------------------------------------------
# load_times.json (en STATE_DIR) guarda la duración de la última carga
# completa de cada modelo, para estimar cuánto falta hasta que esté activo:
#   {id: {"ts": fin_epoch, "dur": segundos, "session": inicio_epoch}}
# La sesión de carga se cierra cuando /health reporta loaded=true. Si el
# start vino de esta web hay hora exacta (_PEND); si vino de la CLI se
# aproxima con la primera observación del modelo arrancando (_SESS, error ~5 s).
LOAD_FILE = STATE_DIR / "load_times.json"
_PEND: dict = {"model": None, "t": None}
_SESS: dict = {"model": None, "t": None}
_PLOCK = threading.Lock()


def _read_load_times():
    try:
        return json.loads(LOAD_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_load_times(data):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = LOAD_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(LOAD_FILE)
    except Exception:
        pass


def track_loading(act, health):
    """Cierra la carga en curso cuando el motor reporta loaded y persiste la
    duración. Devuelve el historial {id: registro} para la UI."""
    now = time.time()
    data = _read_load_times()
    with _PLOCK:
        # Descartar sesiones de un modelo que ya no es el activo.
        if _PEND["model"] and act and _PEND["model"] != act:
            _PEND["model"] = _PEND["t"] = None
        if _SESS["model"] and act and _SESS["model"] != act:
            _SESS["model"] = _SESS["t"] = None
        pmodel, pt = _PEND["model"], _PEND["t"]
        smodel, stime = _SESS["model"], _SESS["t"]
    if act and health.get("loaded"):
        # Carga terminada: dur = ahora - inicio de la sesión.
        start = pt if pmodel == act else stime
        if start is not None and (data.get(act) or {}).get("session") != start:
            data[act] = {"ts": now, "dur": round(max(0.0, now - start), 1),
                         "session": start}
            _write_load_times(data)
        with _PLOCK:
            if pmodel == act:
                _PEND["model"] = _PEND["t"] = None
            if smodel == act:
                _SESS["model"] = _SESS["t"] = None
    elif act and not health.get("loaded"):
        # El motor arrancó sin start propio (CLI): hora aproximada de inicio.
        if pmodel != act and smodel != act:
            with _PLOCK:
                if _SESS["model"] != act:
                    _SESS["model"], _SESS["t"] = act, now
    return data


def read_boot_model():
    """Id del modelo de arranque guardado; DEFAULT_BOOT si no hay fichero."""
    try:
        lines = BOOT_FILE.read_text(encoding="utf-8").splitlines()
        return lines[0].strip() if lines and lines[0].strip() else DEFAULT_BOOT
    except Exception:
        return DEFAULT_BOOT


def write_boot_model(model_id):
    """Guarda el modelo de arranque. Solo acepta ids de modelos descubiertos
    (la ruta del fichero es fija, el nombre nunca se interpola). Devuelve
    False si el id no existe o no se pudo escribir."""
    known = {m["id"] for m in discover_models()}
    if model_id not in known:
        return False
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = BOOT_FILE.with_suffix(".tmp")
        tmp.write_text(model_id + "\n", encoding="utf-8")
        tmp.replace(BOOT_FILE)
        return True
    except Exception:
        return False


def read_ui_view():
    """Vista de la UI guardada; DEFAULT_VIEW si no hay fichero o es inválida."""
    try:
        v = VIEW_FILE.read_text(encoding="utf-8").strip()
        return v if v in UI_VIEWS else DEFAULT_VIEW
    except Exception:
        return DEFAULT_VIEW


def write_ui_view(view):
    """Guarda la vista elegida para la UI. False si no es una vista conocida."""
    if view not in UI_VIEWS:
        return False
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = VIEW_FILE.with_suffix(".tmp")
        tmp.write_text(view + "\n", encoding="utf-8")
        tmp.replace(VIEW_FILE)
        return True
    except Exception:
        return False


def read_ui_engines():
    """Motores que se muestran en la UI; [] = todos (patrón de ui_view)."""
    try:
        raw = ENGINES_FILE.read_text(encoding="utf-8").strip()
        return [e.strip() for e in raw.replace("\n", ",").split(",") if e.strip()]
    except Exception:
        return []


def write_ui_engines(engines):
    """Guarda qué motores se muestran en la UI. [] = todos."""
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = ENGINES_FILE.with_suffix(".tmp")
        tmp.write_text(",".join(engines) + "\n", encoding="utf-8")
        tmp.replace(ENGINES_FILE)
        return True
    except Exception:
        return False


# --- Control de ventiladores por BMC (Supermicro X9SRE, IPMI OEM) -----------
# La BMC solo admite 3 modos globales de ventilador — NO hay duty PWM por
# ventilador ni por zona (verificado en banco 2026-12-22 con fw 3.50: 0x70 0x66
# rechazado con 0xcc en todos los formatos; 0x91 0x5A aceptado pero sin efecto;
# modos 0x03/0x04 no soportados):
#   standard=0x00 (curva termica CPU/PCH), full=0x01 (100%), optimal=0x02 (~30%).
# Modelo de control: una fila («slot») por ventilador en la topbar — cada una
# con su conector de placa (qué conector sigue la fila), RPM en vivo y objetivo
# (Auto = curva por temp de GPU, o % fijo). El modo BMC satisface al ventilador
# MAS exigente: % fijo maximo -> modo (<40%->optimal, <90%->standard,
# >=90%->full); si todos van en Auto manda la curva (daemon 10 s, histeresis
# 3 °C). Config en STATE_DIR/fan_config.json: slots [{connector, target}]; los
# ventiladores que se conecten se anaden solos. El modo se REAPLICA al arrancar
# el servicio (el BMC lo pierde si se resetea). ipmitool via sudo -n (el
# servicio corre como david; /dev/ipmi0 es root): /etc/sudoers.d/supermicro-fans
# con los comandos exactos. Clases legadas mode/manual: en desuso (se ignoran).
FAN_FILE = STATE_DIR / "fan_config.json"
FAN_MODES = {"standard": 0x00, "full": 0x01, "optimal": 0x02}
FAN_BYTE2NAME = {f"{v:02x}": k for k, v in FAN_MODES.items()}
FAN_TARGETS = ("auto", "autocpu", "30", "50", "75", "100")
FAN_RANK = {"optimal": 0, "standard": 1, "full": 2}
FAN_DEFAULTS = {"enabled": True, "slots": None,
                "optimal_below": 55.0, "standard_below": 70.0, "hysteresis": 3.0,
                "cpu_optimal_below": 50.0, "cpu_standard_below": 65.0,
                "night": {"start": "22:00", "end": "08:00", "cap": "standard"}}
_FAN_CACHE = {"ts": 0.0, "data": None}
_FAN_STATE = {"daemon": False, "target": None, "last_change": None,
              "temps": [], "cpu": None}
_FANLOCK = threading.Lock()
_IPMITOOL = shutil.which("ipmitool") or "/usr/bin/ipmitool"


def _fan_cfg():
    cfg = dict(FAN_DEFAULTS)
    try:
        cfg.update(json.loads(FAN_FILE.read_text(encoding="utf-8")))
    except Exception:
        pass
    if cfg.get("slots") is None:
        cfg["slots"] = []
    return cfg


def _fan_cfg_write(cfg):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = FAN_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg, indent=1), encoding="utf-8")
        tmp.replace(FAN_FILE)
        return True
    except Exception:
        return False


def _ipmi(args, timeout=8):
    """ipmitool via sudo -n (NOPASSWD en sudoers). None si no es alcanzable."""
    try:
        pr = subprocess.run(["sudo", "-n", _IPMITOOL, *args],
                            capture_output=True, text=True, timeout=timeout)
        return pr.stdout if pr.returncode == 0 else None
    except Exception:
        return None


def fan_snapshot():
    """{zones: [{name, rpm, status}], mode: byte, mode_name, cpu_temp} — cache ~8 s."""
    now = time.time()
    with _FANLOCK:
        if _FAN_CACHE["data"] is not None and now - _FAN_CACHE["ts"] < 8:
            return _FAN_CACHE["data"]
    mode = None
    out = _ipmi(["raw", "0x30", "0x45", "0x00"])
    if out:
        m = re.search(r"\b([0-9a-fA-F]{2})\b", out)
        if m:
            mode = m.group(1).lower()
    zones = []
    out = _ipmi(["sdr", "type", "Fan"])
    if out:
        for line in out.splitlines():
            f = [x.strip() for x in line.split("|")]
            if len(f) >= 5:
                rpm = None
                m = re.match(r"([\d.]+)", f[4])
                if m:
                    rpm = int(float(m.group(1)))
                zones.append({"name": f[0], "rpm": rpm, "status": f[2]})
    cpu_temp = None
    out = _ipmi(["sdr", "type", "Temperature"])
    if out:
        for line in out.splitlines():
            f = [x.strip() for x in line.split("|")]
            if len(f) >= 5 and f[0].upper().startswith("CPU"):
                m = re.match(r"([\d.]+)", f[4])
                if m:
                    cpu_temp = float(m.group(1))
                break
    snap = {"zones": zones, "mode": mode,
            "mode_name": FAN_BYTE2NAME.get(mode) if mode else None,
            "cpu_temp": cpu_temp}
    with _FANLOCK:
        _FAN_CACHE["ts"], _FAN_CACHE["data"] = now, snap
    return snap


def fan_apply(name):
    """Fija el modo de la BMC (standard|full|optimal). True si lo acepto."""
    code = FAN_MODES.get(name)
    if code is None:
        return False
    with _FANLOCK:
        _FAN_CACHE["ts"] = 0.0
    return _ipmi(["raw", "0x30", "0x45", "0x01", f"0x{code:02x}"]) is not None


def _fan_mode_for_pct(pct):
    """Objetivo % fijo -> modo BMC mas proximo (no hay duty intermedio)."""
    pct = float(pct)
    if pct < 40:
        return "optimal"
    if pct < 90:
        return "standard"
    return "full"


def _fan_curve(tmax, cur, lo, hi, h):
    """Curva de 3 niveles con histéresis (misma forma para temp de GPU o CPU)."""
    if cur == "optimal":
        if tmax >= lo + h:
            return "standard" if tmax < hi + h else "full"
        return "optimal"
    if cur == "standard":
        if tmax < lo - h:
            return "optimal"
        if tmax >= hi + h:
            return "full"
        return "standard"
    if tmax < hi - h:  # full (o desconocido): baja al cruzar el umbral
        return "standard" if tmax >= lo - h else "optimal"
    return "full"


def _fan_target(tmax, cur, cfg):
    """Curva de 3 niveles desde la temp de GPU (objetivo auto), con histeresis."""
    return _fan_curve(tmax, cur, float(cfg.get("optimal_below", 55)),
                      float(cfg.get("standard_below", 70)), float(cfg.get("hysteresis", 3)))


def _fan_target_cpu(cpu, cur, cfg):
    """Curva desde la temp de CPU (objetivo autocpu); None si el sensor no reporta."""
    if cpu is None:
        return None
    return _fan_curve(cpu, cur, float(cfg.get("cpu_optimal_below", 50)),
                      float(cfg.get("cpu_standard_below", 65)), float(cfg.get("hysteresis", 3)))


def _fan_in_night(cfg):
    """True si ahora esta dentro de la ventana nocturna night.start..night.end
    (cruza medianoche si start > end). Config: {"start": "22:00", "end": "08:00",
    "cap": "standard"}."""
    night = cfg.get("night") or {}
    try:
        sh, sm = (int(x) for x in str(night.get("start", "")).split(":"))
        eh, em = (int(x) for x in str(night.get("end", "")).split(":"))
    except Exception:
        return False
    now = time.localtime()
    t = now.tm_hour * 60 + now.tm_min
    s, e = sh * 60 + sm, eh * 60 + em
    if s == e:
        return False
    return (t >= s or t < e) if s > e else (s <= t < e)


def _fan_effective_mode(cfg, curve_gpu, curve_cpu):
    """Modo que satisface a todos los ventiladores: MAXIMO de los modos de cada
    fila (objetivo % fijo -> modo mas proximo; auto -> curva de temp de GPU;
    autocpu -> curva de temp de CPU). Sin filas: la curva de GPU. De noche el
    resultado se TOPEA a night.cap (p.ej. 'standard' ~= 3900-4000 RPM en vez
    de 6900 en full) para bajar el ruido horario nocturno."""
    modes = []
    for s in (cfg.get("slots") or []):
        t = str(s.get("target", "auto"))
        if t == "autocpu":
            m = curve_cpu
        elif t != "auto":
            m = _fan_mode_for_pct(t)
        else:
            m = curve_gpu
        if m:
            modes.append(m)
    eff = max(modes, key=lambda m: FAN_RANK.get(m, -1)) if modes else curve_gpu
    night = cfg.get("night") or {}
    cap = night.get("cap")
    if (eff and cap in FAN_RANK and _fan_in_night(cfg)
            and FAN_RANK[eff] > FAN_RANK[cap]):
        eff = cap
    return eff


def _fan_ensure_slots(cfg, snap):
    """Siembra los slots la primera vez (un slot por ventilador conectado) y
    anade automaticamente los que se conecten despues. Mutaa y persiste."""
    zones = snap.get("zones") or []
    slots = cfg.get("slots")
    if not slots:
        conn = [z["name"] for z in zones if z.get("rpm") is not None]
        if conn:
            cfg["slots"] = [{"connector": c, "target": "auto"} for c in conn]
            _fan_cfg_write(cfg)
        return cfg
    # Dedup: ante duplicados (config heredada), conservar la primera fila.
    seen = set()
    ded = []
    for s in slots:
        c = s.get("connector")
        if c not in seen:
            seen.add(c)
            ded.append(s)
    changed = len(ded) != len(slots)
    slots = ded
    added = False
    for z in zones:
        if z.get("rpm") is not None and z["name"] not in seen:
            slots.append({"connector": z["name"], "target": "auto"})
            added = True
            seen.add(z["name"])
    if added or changed:
        cfg["slots"] = slots
        _fan_cfg_write(cfg)
    return cfg


def fan_ui_state():
    cfg = _fan_cfg()
    snap = fan_snapshot()
    cfg = _fan_ensure_slots(cfg, snap)
    with _FANLOCK:
        st = dict(_FAN_STATE)
    return {"zones": snap["zones"], "mode": snap["mode"],
            "mode_name": snap["mode_name"], "cpu_temp": snap.get("cpu_temp"),
            "daemon": st, "night": cfg.get("night"),
            "slots": cfg.get("slots") or [],
            "cfg": {k: cfg.get(k) for k in ("enabled", "optimal_below",
                                            "standard_below", "cpu_optimal_below",
                                            "cpu_standard_below")}}


def _fan_apply_now(cfg):
    """Aplica ya el modo efectivo (sin esperar al proximo ciclo del daemon)."""
    try:
        snap = fan_snapshot()
        temps = [g["temp"] for g in gpu_info() if g.get("temp") is not None]
        cur = snap.get("mode_name")
        if not cur:
            return
        cg = _fan_target(max(temps), cur, cfg) if temps else None
        cc = _fan_target_cpu(snap.get("cpu_temp"), cur, cfg)
        eff = _fan_effective_mode(cfg, cg, cc)
        if eff and eff != cur:
            fan_apply(eff)
    except Exception:
        pass


def fan_set_action(data):
    """cmd=set_fan: fan_enabled=0|1 (maestro) o fan_mode legado
    auto|standard|full|optimal (fija el MISMO objetivo en todos los slots:
    auto / 30 / 50 / 75 / 100)."""
    cfg = _fan_cfg()
    snap = fan_snapshot()
    cfg = _fan_ensure_slots(cfg, snap)
    en = (data.get("fan_enabled") or [""])[0]
    m = (data.get("fan_mode") or [""])[0]
    legacy = {"auto": "auto", "standard": "50", "optimal": "30", "full": "100"}
    if m and m in legacy:
        for s in cfg["slots"]:
            s["target"] = legacy[m]
    if en in ("0", "1"):
        cfg["enabled"] = (en == "1")
    ns = (data.get("fan_night_start") or [""])[0]
    ne = (data.get("fan_night_end") or [""])[0]
    nc = (data.get("fan_night_cap") or [""])[0]
    if ns or ne or nc:
        night = dict(cfg.get("night") or {})
        if ns: night["start"] = ns
        if ne: night["end"] = ne
        if nc in ("optimal", "standard", "full"): night["cap"] = nc
        cfg["night"] = night
    if not _fan_cfg_write(cfg):
        return False, "no se pudo guardar la config de ventiladores"
    with _FANLOCK:
        _FAN_CACHE["ts"] = 0.0
    _fan_apply_now(cfg)
    return True, ("fans: auto" if m == "auto" else
                  f"fans: {m}" if m else
                  ("fans activados" if en == "1" else "fans desactivados"))


def fan_set_slot(data):
    """cmd=set_fan_slot&index=N&connector=X|target=Y: reasigna el conector que
    sigue la fila N o le fija el objetivo (auto|30|50|75|100)."""
    cfg = _fan_cfg()
    snap = fan_snapshot()
    cfg = _fan_ensure_slots(cfg, snap)
    try:
        i = int((data.get("index") or [""])[0])
    except ValueError:
        return False, "indice de ventilador invalido"
    slots = cfg["slots"]
    if not (0 <= i < len(slots)):
        return False, "linea de ventilador inexistente"
    conns = [z["name"] for z in snap["zones"]] or \
            ["FAN 1", "FAN 2", "FAN 3", "FAN 4", "FAN A"]
    c = (data.get("connector") or [""])[0]
    t = (data.get("target") or [""])[0]
    if c:
        if c not in conns:
            return False, f"conector {c} desconocido"
        if c != slots[i]["connector"]:
            # Si otra fila ya sigue ese conector, INTERCAMBIAR las dos filas
            # (evita duplicados y huerfanos al reasignar).
            for j, s in enumerate(slots):
                if j != i and s.get("connector") == c:
                    s["connector"] = slots[i]["connector"]
                    break
            slots[i]["connector"] = c
    if t:
        if t not in FAN_TARGETS:
            return False, "objetivo invalido"
        slots[i]["target"] = t
    if not _fan_cfg_write(cfg):
        return False, "no se pudo guardar"
    with _FANLOCK:
        _FAN_CACHE["ts"] = 0.0
    _fan_apply_now(cfg)
    detalle = (f"conector {c}" if c else "") + \
              (" · " if c and t else "") + \
              ("objetivo auto (CPU)" if t == "autocpu" else
               f"objetivo {t}%" if t and t not in ("auto", "autocpu") else
               ("objetivo auto" if t else ""))
    return True, f"ventilador {i + 1}: {detalle}".strip(": ").rstrip()


def fan_daemon():
    """Hilo: fija el modo BMC para satisfacer a todos los ventiladores
    (% fijo maximo, o curva por temp de GPUs si todos van en Auto)."""
    while True:
        try:
            cfg = _fan_cfg()
            if not cfg.get("enabled"):
                with _FANLOCK:
                    _FAN_STATE["daemon"] = False
                    _FAN_STATE["target"] = None
                time.sleep(10)
                continue
            temps = [g["temp"] for g in gpu_info() if g.get("temp") is not None]
            snap = fan_snapshot()
            cfg = _fan_ensure_slots(cfg, snap)
            cur = snap.get("mode_name")
            with _FANLOCK:
                _FAN_STATE["temps"] = temps
                _FAN_STATE["cpu"] = snap.get("cpu_temp")
                _FAN_STATE["daemon"] = True
            cg = _fan_target(max(temps), cur, cfg) if (temps and cur) else None
            cc = _fan_target_cpu(snap.get("cpu_temp"), cur, cfg) if cur else None
            eff = _fan_effective_mode(cfg, cg, cc)
            with _FANLOCK:
                _FAN_STATE["target"] = eff
            if eff and cur and eff != cur:
                if fan_apply(eff):
                    with _FANLOCK:
                        _FAN_STATE["last_change"] = time.time()
        except Exception:
            pass
        time.sleep(10)


# --- Backups desde la web (punto de rollback del stack) ---------------------
# El panel «Backups» crea y restaura puntos de rollback del stack de trabajo
# sin terminal:
#
#   Crear   comprime en BACKUP_DIR/backup_<ts>/ (data.tar.zst + meta.json +
#           systemd/ + Scream-P100.bundle). Tarda ~1 min y corre como job en
#           background: el motor puede seguir sirviendo mientras tanto.
#   Restaurar  detiene el motor (modelctl.sh stop), sobrescribe los árboles
#           con el archive y vuelve a arrancar el modelo de arranque. El
#           proceso web NUNCA se para: su código solo cambia en disco (hace
#           efecto en el próximo reinicio del servicio, como cualquier deploy).
#
# data.tar.zst lleva (rutas absolutas): ENGINE_DIR completo (código, .git,
# build*, .modelctl), STRATA_DIR completo (servidor, .venv, build-vision), la
# carpeta de este script (repo del switcher) y, por modelo: profile.json*,
# model.json y venv/ (ink2). Los pesos de los modelos (GGUF) NO se incluyen:
# son enormes y re-descargables con verificación (setup.sh). Las unidades de
# systemd se guardan de referencia: restaurar /etc requiere sudo y la web no
# lo usa. La retención borra los backups más viejos de BACKUP_KEEP.

_BACKUP_NAME_RE = re.compile(r"^backup_\d{8}_\d{6}$")
_JOB: dict = {"running": False, "phase": "", "started": None, "error": None}
_JOBLOCK = threading.Lock()


def _job_set(**kw):
    with _JOBLOCK:
        _JOB.update(kw)


def _job_busy():
    with _JOBLOCK:
        return _JOB["running"]


def _git_head(path):
    try:
        out = subprocess.run(["git", "-C", str(path), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        return out or None
    except Exception:
        return None


def _backup_members():
    """Rutas absolutas que entran en el backup (existentes, sin duplicadas)."""
    seen, out = set(), []
    for p in (ENGINE_DIR, STRATA_DIR, Path(__file__).resolve().parent):
        rp = os.path.realpath(str(p))
        if p.exists() and rp not in seen:
            seen.add(rp)
            out.append(str(p))
    for m in discover_models():
        d = Path(m["dir"])
        for f in sorted(d.glob("profile.json*")):
            out.append(str(f))
        mf = d / "model.json"
        if mf.exists():
            out.append(str(mf))
        if (d / "venv").is_dir():
            out.append(str(d / "venv"))
    return out


def _list_backups():
    out = []
    try:
        entries = sorted(BACKUP_DIR.iterdir(), reverse=True)
    except Exception:
        return out
    for d in entries:
        if not d.is_dir() or not _BACKUP_NAME_RE.match(d.name):
            continue
        try:
            meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        data = d / "data.tar.zst"
        out.append({
            "id": d.name,
            "created": meta.get("created", ""),
            "size_mb": round(data.stat().st_size / 1e6, 1) if data.exists() else 0.0,
            "engine_head": meta.get("engine_head") or "",
            "has_data": data.exists(),
        })
    return out


def _prune_backups():
    """Conserva los BACKUP_KEEP más recientes (el nombre lleva el timestamp)."""
    if BACKUP_KEEP <= 0:
        return
    names = sorted((d.name for d in BACKUP_DIR.iterdir()
                    if d.is_dir() and _BACKUP_NAME_RE.match(d.name)), reverse=True)
    for old in names[BACKUP_KEEP:]:
        shutil.rmtree(BACKUP_DIR / old, ignore_errors=True)


def _do_backup():
    try:
        bk = BACKUP_DIR / ("backup_" + time.strftime("%Y%m%d_%H%M%S"))
        bk.mkdir(parents=True)
        _job_set(phase="preparando metadatos")
        sysd = bk / "systemd"
        sysd.mkdir()
        unit = Path("/etc/systemd/system/strata-switcher.service")
        if unit.exists():
            shutil.copy2(unit, sysd / unit.name)
        dropin = unit.parent / (unit.name + ".d")
        if dropin.is_dir():
            shutil.copytree(dropin, sysd / dropin.name)
        if (ENGINE_DIR / ".git").exists():  # copia portátil del repo (complemento)
            try:
                subprocess.run(["git", "-C", str(ENGINE_DIR), "bundle", "create",
                                str(bk / "Scream-P100.bundle"), "--all"],
                               capture_output=True, text=True, timeout=180)
            except Exception:
                pass  # el bundle es complemento; si falla, no rompe el backup
        meta = {
            "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "host": os.uname().nodename,
            "engine_head": _git_head(ENGINE_DIR),
            "strata_head": _git_head(STRATA_DIR),
            "switcher_head": _git_head(Path(__file__).resolve().parent),
            "models": [m["id"] for m in discover_models()],
            "note": "engine+builds+strata+venvs+profiles+systemd+bundle (sin GGUF)",
        }
        (bk / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
        _job_set(phase="comprimiendo")
        with open(bk / "job.log", "wb") as lf:
            rc = subprocess.run(
                ["tar", "-I", "zstd -T4 -3", "-cf", str(bk / "data.tar.zst"),
                 "--warning=no-file-changed", *_backup_members()],
                stdout=lf, stderr=subprocess.STDOUT, timeout=7200).returncode
        # rc=1: ficheros cambiaron mientras se leían (logs del motor en
        # servicio) — tolerable, el archive sigue siendo válido.
        data = bk / "data.tar.zst"
        if rc not in (0, 1) or not data.exists() or data.stat().st_size < 1000:
            raise RuntimeError(f"tar rc={rc}, ver {bk / 'job.log'}")
        meta["data_bytes"] = data.stat().st_size
        (bk / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
        _prune_backups()
        set_message(f"backup {bk.name} creado ({meta['data_bytes'] / 1e6:.0f} MB)")
        _job_set(running=False, phase="", error=None)
    except Exception as e:
        set_message(f"backup falló: {e}")
        _job_set(running=False, phase="", error=str(e))


def _do_restore(name):
    try:
        if not _BACKUP_NAME_RE.match(name or ""):
            raise RuntimeError("id de backup inválido")
        bk = BACKUP_DIR / name
        data = bk / "data.tar.zst"
        if not data.exists():
            raise RuntimeError(f"{name} no tiene archive")
        _job_set(phase="deteniendo motor")
        run_ctl("stop")
        _job_set(phase="restaurando ficheros")
        p = subprocess.run(["tar", "-I", "zstd", "-xf", str(data), "-C", "/"],
                           capture_output=True, text=True, timeout=7200)
        if p.returncode != 0:
            raise RuntimeError(f"tar rc={p.returncode}: {(p.stdout + p.stderr).strip()[-300:]}")
        # Estado obsoleto del backup: un PID reutilizado haría que el próximo
        # stop_current matara un proceso inocente. start lo reescribe nuevo.
        for f in ("active.pid", "active.name"):
            try:
                (STATE_DIR / f).unlink()
            except OSError:
                pass
        _job_set(phase="arrancando motor")
        boot = read_boot_model()  # ya restaurado desde el backup
        known = {m["id"] for m in discover_models()}
        if boot not in known:
            boot = DEFAULT_BOOT
        with _PLOCK:
            _PEND["model"], _PEND["t"] = boot, time.time()
        _, out = run_ctl("start", boot)
        set_message(f"backup {name} restaurado — {out}")
        _job_set(running=False, phase="", error=None)
    except Exception as e:
        set_message(f"restauración falló: {e}")
        _job_set(running=False, phase="", error=str(e))


def start_backup_job():
    with _JOBLOCK:
        if _JOB["running"]:
            return False
        _JOB.update(running=True, phase="preparando", started=time.time(), error=None)
    threading.Thread(target=_do_backup, daemon=True).start()
    return True


def start_restore_job(name):
    with _JOBLOCK:
        if _JOB["running"]:
            return False
        _JOB.update(running=True, phase="deteniendo motor", started=time.time(), error=None)
    threading.Thread(target=_do_restore, args=(name,), daemon=True).start()
    return True


def delete_backup(name):
    if not _BACKUP_NAME_RE.match(name or ""):
        return False
    d = BACKUP_DIR / name
    if not d.is_dir():
        return False
    shutil.rmtree(d, ignore_errors=True)
    return not d.exists()


def build_state():
    act = active_id()
    _hurl = ""
    for _m in discover_models():
        if _m["id"] == act:
            _hurl = _m.get("health_url") or ""
            break
    health = engine_health(_hurl)
    load_times = track_loading(act, health)
    boot = read_boot_model()
    models = []
    for m in discover_models():
        st = dict(m)
        # unidad de los PESOS: <dir>/models si existe (ds41-ablit lo symlinke-a
        # a /mnt/sda); si no, el directorio del modelo.
        wdir = Path(m["dir"]) / "models"
        st["storage"] = storage_info(str(wdir) if wdir.exists() else m["dir"])
        st["ready"] = model_ready(m)
        st["running"] = (m["id"] == act)
        st["is_boot"] = (m["id"] == boot)
        st["progress_gb"] = download_progress(m["dir"]) if not st["ready"] else 0.0
        if not st["size_gb"]:  # model.json sin tamaño: el real de los GGUF en disco
            st["size_gb"] = round(download_progress(m["dir"]), 1) or None
        rec = load_times.get(m["id"])
        if rec:  # última carga completa medida: duración y cuándo terminó
            st["last_load_dur"] = rec["dur"]
            st["last_load_ts"] = rec["ts"]
        if st["running"] and not health.get("loaded"):
            # Carga en curso: cuánto lleva y, con histórico, cuánto queda.
            with _PLOCK:
                start = _PEND["t"] if _PEND["model"] == m["id"] else (
                    _SESS["t"] if _SESS["model"] == m["id"] else None)
            if start is not None:
                el = max(0.0, time.time() - start)
                st["load_elapsed"] = round(el)
                if rec:
                    st["load_eta"] = max(0, round(rec["dur"] - el))
        models.append(st)
    log = read_tail(act or "edge0")
    load, up = load_uptime()
    return {
        "active": act,
        "boot_model": boot,
        "view": read_ui_view(),
        "engines": read_ui_engines(),
        "engines_meta": ENGINE_META,
        "status_line": run_ctl("status")[1],
        "engine": health,
        "mem": mem_info(),
        "gpus": gpu_info(),
        "cpu": {"usage": cpu_usage(), "temp": fan_snapshot().get("cpu_temp")},
        "net": net_info(),
        "fans": fan_ui_state(),
        "load": load,
        "uptime_h": up,
        "models": models,
        "log": log,
        "backups": {"job": dict(_JOB), "list": _list_backups(),
                    "dir": str(BACKUP_DIR), "keep": BACKUP_KEEP},
        "message": take_message(),
        "ts": time.time(),
    }


_MESSAGE = None
_MLOCK = threading.Lock()


def set_message(msg):
    global _MESSAGE
    with _MLOCK:
        _MESSAGE = msg


def take_message():
    global _MESSAGE
    with _MLOCK:
        msg, _MESSAGE = _MESSAGE, None
    return msg


HTML = r"""<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Scream P100 · Model Switcher</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Ctext x='32' y='52' font-size='56' text-anchor='middle'%3E%F0%9F%98%B1%3C/text%3E%3C/svg%3E">
<style>
  :root {
    --bg: #0b0e13; --panel: #13171f; --panel2: #0e1218; --border: #1f2733;
    --text: #e8edf4; --muted: #8b96a5; --accent: #35c08a; --accent-dim: #1d3f2e;
    --amber: #e2a33f; --red: #d95b52; --mono: ui-monospace,'SF Mono',Cascadia Code,Consolas,monospace;
  }
  * { box-sizing: border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
         font:15px/1.45 'Inter',-apple-system,'Segoe UI',Roboto,sans-serif; }
  .wrap { max-width: 1260px; margin: 0 auto; padding: 24px 18px 40px; }
  header { display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:6px; }
  .mark { flex-shrink:0; font-size:27px; line-height:1; }
  .logo { font-weight:800; font-size:21px; letter-spacing:.2px; }
  .logo b { color: var(--accent); }
  .host { color: var(--muted); font-size: 13px; font-variant-numeric:tabular-nums; }
  #hostline { display:flex; align-items:center; gap:7px; flex-wrap:wrap; }
  #hostline .k { color: var(--muted); }
  /* Barra superior: UNA sola línea — tarjetas de altura igual (grid stretch).
     RAM+cache y las GPUs van apiladas dentro de su tarjeta; el topbar es
     grid max-content, así que CADA valor cambiable tiene una caja de ancho
     fijo = su peor caso (tabular-nums heredado de .stat + min-width +
     text-align:right): si el contenido cabe siempre en la caja, la tarjeta
     nunca cambia de ancho y no hay baile de caracteres al refrescar. */
  .topbar { display:grid; grid-auto-flow:column; grid-auto-columns:max-content;
            gap:6px; align-items:stretch; margin:14px 0 22px; overflow-x:auto; }
  .stat { background:var(--panel); border:1px solid var(--border); border-radius:10px;
          padding:9px 10px; font-size:13px; display:flex; gap:8px; align-items:center;
          font-variant-numeric:tabular-nums; }
  /* align-items:stretch anula el center heredado de .stat: en columna
     centraba horizontalmente las filas (la cache salía centrada). */
  .stat2 { flex-direction:column; gap:5px; justify-content:center; align-items:stretch; }
  .stat2 .srow { display:flex; gap:8px; align-items:center; white-space:nowrap; }
  .vram   { min-width:10.5ch; text-align:right; }  /* «15.7/16 GB» */
  .vutil  { min-width:4.5ch; text-align:right; }   /* «100%» */
  .vwatt  { min-width:4.5ch; text-align:right; }   /* «250W» */
  .vtemp  { min-width:5ch; text-align:right; }     /* «100°C» */
  .vram2  { min-width:14ch; text-align:right; }    /* «251.7/251.7 GB» */
  .vcache { min-width:8ch; text-align:right; }     /* «251.7 GB» */
  .vcpu   { min-width:12ch; text-align:right; }    /* «100% · 100°C» */
  .vmode  { min-width:8ch; text-align:right; }     /* «standard» (modo BMC) */
  .vrpm   { min-width:8ch; text-align:right; }     /* «3525 RPM» */
  .vnet   { min-width:10ch; text-align:right; }    /* «125.0 MB/s» (bajada/subida) */
  .vnetlink { min-width:16ch; text-align:right; }  /* «eno1 · 1000 Mb/s» (enlace) */
  /* el desplegable de objetivo no debe cambiar de ancho segun la opcion
     elegida (Auto (GPU) vs 100%): caja fija al option mas ancha */
  select.fanslot[data-f="target"] { min-width:13ch; }
  .stat .k { color: var(--muted); }
  .bar { width:70px; height:6px; background:#1c2330; border-radius:3px; overflow:hidden; }
  .bar i { display:block; height:100%; background:var(--accent); border-radius:3px; transition:width .4s; }
  /* cuatro modelos en una línea; 2 y 1 al achicar */
  .grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:12px; }
  @media (max-width:1040px){ .grid{grid-template-columns:repeat(2,minmax(0,1fr))} }
  @media (max-width:620px){ .grid{grid-template-columns:1fr} }
  .card { background:var(--panel); border:1px solid var(--border); border-radius:14px;
          padding:16px; position:relative; display:flex; flex-direction:column;
          transition:border-color .3s, box-shadow .3s; }
  .card.running { border-color:var(--accent); box-shadow:0 0 0 1px var(--accent-dim), 0 6px 24px rgba(53,192,138,.08); }
  .card-top { display:flex; justify-content:space-between; align-items:flex-start; gap:8px; }
  .name { font-size:15px; font-weight:700; }
  .quant { font-size:11px; color:var(--muted); margin-top:2px; }
  .desc { font-size:12px; color:var(--muted); margin:7px 0 9px; }
  .chips { display:flex; flex-wrap:wrap; gap:5px; margin-bottom:10px; }
  .chip { font-size:10px; padding:2px 8px; border-radius:99px; border:1px solid var(--border);
          color:#b9c4d1; background:var(--panel2); }
  .chip.disk { border-color:var(--accent-dim); color:#9fb3c8; cursor:help; }
  .pill { font-size:10px; font-weight:700; letter-spacing:.8px; padding:4px 10px; border-radius:99px;
          text-transform:uppercase; white-space:nowrap; }
  .p-on { background:var(--accent-dim); color:#6ee7b7; border:1px solid #2b5c40; }
  .p-load { background:#3a2c15; color:#f0c67a; border:1px solid #5a4522; animation:blink 1.6s infinite; }
  .p-off { background:#1a1f27; color:#7d8896; border:1px solid var(--border); }
  .p-warn { background:#2d1a1a; color:#d98a82; border:1px solid #4a2f2f; }
  @keyframes blink { 50% { opacity:.45; } }
  .card-actions { display:flex; justify-content:space-between; gap:8px; margin-top:auto; }
  button { font:inherit; font-size:13px; font-weight:600; border-radius:9px; padding:8px 16px;
           cursor:pointer; border:1px solid transparent; transition:background .2s, opacity .2s; }
  .btn-go { background:var(--accent); color:#08130c; }
  .btn-go:hover { background:#42d99e; }
  .btn-stop { background:transparent; color:var(--red); border-color:#4a2f2f; }
  .btn-stop:hover { background:#241717; }
  .btn-boot { background:transparent; color:var(--muted); border-color:var(--border);
              font-size:12px; padding:6px 10px; }
  .btn-boot:hover { color:var(--text); background:var(--panel2); }
  .btn-boot.on { color:var(--amber); border-color:#5a4522; background:#3a2c15; font-weight:700; }
  button:disabled { opacity:.35; cursor:not-allowed; }
  .dl { font-size:12px; color:var(--amber); margin-bottom:10px; font-family:var(--mono); }
  .dlbar { height:4px; background:#1c2330; border-radius:2px; margin-top:4px; overflow:hidden; }
  .dlbar i { display:block; height:100%; background:var(--amber); border-radius:2px; transition:width .5s; }
  .logwrap { margin-top:24px; background:var(--panel); border:1px solid var(--border); border-radius:14px; }
  .loghead { display:flex; justify-content:space-between; align-items:center; padding:12px 16px;
             border-bottom:1px solid var(--border); font-size:13px; }
  .loghead .k { color:var(--muted); }
  pre { margin:0; padding:12px 16px; font:12px/1.45 var(--mono); color:#a8b4c2;
        max-height:320px; overflow-y:auto; white-space:pre-wrap; }
  .toast { position:fixed; right:20px; bottom:20px; background:#182029; border:1px solid var(--border);
           border-left:3px solid var(--accent); padding:12px 18px; border-radius:10px; font-size:13px;
           box-shadow:0 8px 30px rgba(0,0,0,.4); opacity:0; transform:translateY(10px); transition:.3s; max-width:420px; }
  .toast.show { opacity:1; transform:none; }
  .modal-bg { position:fixed; inset:0; background:rgba(4,6,9,.7); display:none;
              align-items:center; justify-content:center; z-index:20; backdrop-filter: blur(2px); }
  .modal-bg.open { display:flex; }
  .modal { background:var(--panel); border:1px solid var(--border); border-radius:16px;
           padding:22px; max-width:440px; width:92%; box-shadow:0 20px 60px rgba(0,0,0,.5); }
  .modal h3 { margin:0 0 10px; font-size:17px; }
  .modal p { font-size:13px; color:var(--muted); margin:0 0 18px; }
  .modal .card-actions { justify-content:flex-end; }
    .bkjob { padding:9px 16px 0; font:12px/1.5 var(--mono); color:var(--amber); }
  #bkerr { padding:9px 16px 0; font:12px/1.5 var(--mono); color:var(--red); }
  .bkrow { display:flex; align-items:center; gap:10px; flex-wrap:wrap;
           padding:8px 16px; border-top:1px solid var(--border); font-size:12px; }
  .bkname { font-family:var(--mono); }
  .bkmeta { color:var(--muted); font:11px/1.5 var(--mono); }
  .bkbtns { margin-left:auto; display:flex; gap:6px; }
  .bkbtns button { font-size:11px; padding:4px 10px; }
  footer { margin-top:28px; font-size:12px; color:#5c6674; text-align:center; }
  footer .sig { margin-top:6px; }
  footer a { color:var(--accent); text-decoration:none; display:inline-flex; align-items:center; gap:5px; }
  footer a:hover { color:#42d99e; text-decoration:underline; }
  footer a svg { width:13px; height:13px; fill:currentColor; flex-shrink:0; }
  .dot { width:8px; height:8px; border-radius:50%; background:var(--accent); flex-shrink:0; }
  .dot.hot { background: var(--amber); }
  .dot.crit { background: var(--red); }
  /* línea de tiempos de carga en cada tarjeta (última carga / carga en curso) */
  .loadinfo { font:11px/1.5 var(--mono); color:var(--muted); margin:0 0 9px; }
  .loadinfo.now { color:var(--amber); }
  /* Pestañas Modelos/Vistas + selector de vista en la barra superior */
  .tabs { display:flex; gap:4px; margin:2px 0 16px; border-bottom:1px solid var(--border); }
  .tab { background:transparent; color:var(--muted); border:none; border-bottom:2px solid transparent;
         border-radius:0; padding:8px 14px; font-size:14px; font-weight:600; }
  .tab:hover { color:var(--text); }
  .tab.on { color:var(--accent); border-bottom-color:var(--accent); }
  .setgrid { display:grid; gap:14px; }
  .setsec { background:var(--panel2); border:1px solid var(--border); border-radius:10px; padding:12px 14px; }
  .sethead { font-size:12px; letter-spacing:.08em; color:var(--accent); font-weight:700; margin-bottom:8px; }
  .sethint { font-size:11px; color:var(--muted); margin-top:6px; }
  .engbox { display:flex; flex-wrap:wrap; gap:8px 14px; margin-top:6px; }
  .engbox label { font-size:12px; display:flex; gap:5px; align-items:center; cursor:pointer; }
  .viewsel { font:inherit; font-size:12px; background:var(--panel2); color:var(--text);
             border:1px solid var(--border); border-radius:7px; padding:4px 6px; }
  /* Vista «Agrupada por motor» */
  .gsec { margin-bottom:18px; }
  .ghead { display:flex; align-items:center; gap:8px; font-size:12px; font-weight:700;
           color:var(--muted); text-transform:uppercase; letter-spacing:.6px;
           padding:6px 2px; cursor:pointer; user-select:none; }
  .ghead:hover { color:var(--text); }
  .ghead .cnt { font-weight:400; text-transform:none; }
  /* Vista «Tabla compacta» */
  .mtable { width:100%; border-collapse:collapse; background:var(--panel);
            border:1px solid var(--border); border-radius:14px; font-size:13px; }
  .mtable th { text-align:left; font-size:11px; text-transform:uppercase; letter-spacing:.5px;
               color:var(--muted); padding:9px 12px; border-bottom:1px solid var(--border);
               background:var(--panel2); }
  .mtable td { padding:8px 12px; border-bottom:1px solid var(--border); vertical-align:middle; }
  .mtable tr:last-child td { border-bottom:none; }
  .mtable tr.running td { background:rgba(53,192,138,.05); }
  .mtable .tname { font-weight:700; }
  .mtable .tquant { font-size:11px; color:var(--muted); }
  .tchip { font-size:10px; padding:1px 7px; border-radius:99px; border:1px solid var(--border);
           color:#b9c4d1; background:var(--panel2); margin-right:4px; white-space:nowrap; }
  .tchip.disk { border-color:var(--accent-dim); color:#9fb3c8; cursor:help; }
  .mtable .tact { display:flex; gap:6px; justify-content:flex-end; }
  .mtable .tact button { font-size:11px; padding:4px 10px; }
  /* Vista «Mini» */
  .miniwrap { background:var(--panel); border:1px solid var(--border); border-radius:14px; overflow:hidden; }
  .minirow { display:flex; align-items:center; gap:10px; padding:7px 14px;
             border-bottom:1px solid var(--border); font-size:13px; }
  .minirow:last-child { border-bottom:none; }
  .minirow.running { background:rgba(53,192,138,.05); }
  .minirow .mname { font-weight:700; }
  .minirow .meng { font:11px var(--mono); color:var(--muted); }
  .minirow .mact { margin-left:auto; display:flex; gap:6px; }
  .minirow .mact button { font-size:11px; padding:3px 10px; }
  /* Pestaña «Vistas»: galería con previsualización de cada vista */
  .vgallery { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:14px; }
  @media (max-width:900px){ .vgallery{grid-template-columns:1fr} }
  .vpanel { background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:16px; }
  .vpanel.cur { border-color:var(--accent); box-shadow:0 0 0 1px var(--accent-dim); }
  .vhead { display:flex; align-items:center; gap:10px; margin-bottom:6px; flex-wrap:wrap; }
  .vhead b { font-size:15px; }
  .vuse { margin-left:auto; font-size:12px; padding:6px 12px; }
  .vdesc { font-size:12px; color:var(--muted); margin-bottom:12px; min-height:34px; }
  .vprev { background:var(--panel2); border:1px solid var(--border); border-radius:10px;
           padding:10px; min-height:110px; }
  .pv-card { background:var(--panel); border:1px solid var(--border); border-radius:10px;
             padding:9px 11px; }
  .pv-card.running { border-color:var(--accent); }
  .pv-card .name { font-size:13px; }
  .pv-card .quant { font-size:11px; }
  .pv-grid2 { display:grid; grid-template-columns:1fr 1fr; gap:7px; }
  .pv-gh { font-size:10px; text-transform:uppercase; letter-spacing:.6px; color:var(--muted);
           margin:7px 0 5px; }
  .pv-gh:first-child { margin-top:0; }
  .pv-row { display:flex; align-items:center; gap:8px; font-size:12px; padding:5px 2px;
            border-bottom:1px solid var(--border); }
  .pv-row:last-child { border-bottom:none; }
  .pv-dot { width:7px; height:7px; border-radius:50%; flex-shrink:0; }
  @media (max-width:620px){ .grid{grid-template-columns:1fr} .wrap{padding:14px 12px 30px}
    .stat{font-size:12px;padding:7px 10px} .bar{width:64px} .logo{font-size:17px} }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="mark">😱</div>
    <div class="logo">Scream <b>P100</b> · Model Switcher</div>
    <div class="host" id="hostline"></div>
  </header>
  <div class="topbar" id="topbar"></div>
  <div class="tabs" id="tabs">
    <button class="tab on" data-tab="modelos">Modelos</button>
    <button class="tab" data-tab="vistas">Vistas</button>
    <button class="tab" data-tab="ajustes">Ajustes</button>
  </div>
  <div id="tab-modelos">
  <div class="grid" id="grid"></div>
  <div class="logwrap">
    <div class="loghead"><span class="k">Log — <span id="logname">—</span></span>
      <label style="font-size:12px;color:var(--muted)"><input type="checkbox" id="autoscroll" checked> auto-scroll</label>
    </div>
    <pre id="log"></pre>
  </div>
  </div>
  <div id="tab-vistas" style="display:none">
    <p style="font-size:13px;color:var(--muted);margin:2px 0 16px">
      Todas las formas de mostrar los modelos de la pantalla principal: los mismos
      datos, cuatro presentaciones. La vista elegida se guarda en el servidor y se
      usa en la pestaña «Modelos» (también cambia desde la pestaña «Ajustes»).</p>
    <div class="vgallery" id="vgallery"></div>
  </div>
  <div id="tab-ajustes" style="display:none">
    <div class="setgrid">
      <div class="setsec">
        <div class="sethead">Apariencia</div>
        <div class="srow"><span class="k">VISTA</span> <select id="viewsel2" class="viewsel"></select></div>
        <div class="srow"><span class="k">MOTORES VISIBLES</span></div>
        <div id="engchkbox" class="engbox"></div>
        <div class="sethint">Qué motores se muestran en todas las vistas. Si se desmarcan todos, se muestran todos de nuevo.</div>
      </div>
      <div class="setsec">
        <div class="sethead">Arranque</div>
        <div class="srow"><span class="k">MODELO DE ARRANQUE</span> <select id="bootsel" class="viewsel"></select></div>
        <div class="sethint">El modelo que se carga solo al arrancar el servidor (lo mismo que ★ en cada tarjeta).</div>
      </div>
      <div class="setsec">
        <div class="sethead">Ventiladores BMC</div>
        <div class="srow"><span class="k">MAESTRO</span>
          <select id="fanmaster" class="viewsel"><option value="1">Activos</option><option value="0">Detenidos</option></select>
          <span class="k">MODO</span>
          <select id="fanmode" class="viewsel">
            <option value="auto">Auto</option><option value="standard">Standard</option>
            <option value="optimal">Optimal</option><option value="full">Full</option>
          </select>
        </div>
        <div id="fanrows"></div>
        <div class="srow" style="margin-top:8px"><span class="k">NOCHE</span>
          <input id="nightstart" class="viewsel nightf" size="5" title="hora de inicio (HH:MM)">
          <span>–</span>
          <input id="nightend" class="viewsel nightf" size="5" title="hora de fin (HH:MM)">
          <select id="nightcap" class="viewsel nightf" title="tope del modo durante la ventana nocturna">
            <option value="optimal">tope Optimal</option><option value="standard">tope Standard</option><option value="full">tope Full</option>
          </select>
        </div>
        <div class="sethint">El modo BMC satisface al ventilador más exigente; de noche el modo se topea para bajar el ruido.</div>
      </div>
      <div class="setsec">
        <div class="sethead">Backups</div>
        <div class="loghead" style="border:none;background:none;padding:0"><span class="k">Backups — <span id="bkdir">—</span> · conservando <span id="bkkeep">—</span></span>
          <button class="btn-boot" id="bknew">＋ Crear backup</button>
        </div>
        <div id="bkjob" style="display:none"></div>
        <div id="bkerr" style="display:none"></div>
        <div id="bklist"></div>
      </div>
    </div>
  </div>
  <footer>modelctl.sh · API del modelo en :8080 · actualización cada 5 s
    <div class="sig">Hecho por <a href="https://github.com/BestiaStudioDeveloper" target="_blank" rel="noopener" title="GitHub de BestiaStudioDeveloper"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 .297c-6.63 0-12 5.373-12 12 0 5.303 3.438 9.8 8.205 11.385.6.113.82-.258.82-.577 0-.285-.01-1.04-.015-2.04-3.338.724-4.042-1.61-4.042-1.61C4.422 18.07 3.633 17.7 3.633 17.7c-1.087-.744.084-.729.084-.729 1.205.084 1.838 1.236 1.838 1.236 1.07 1.835 2.809 1.305 3.495.998.108-.776.417-1.305.76-1.605-2.665-.3-5.466-1.332-5.466-5.93 0-1.31.465-2.38 1.235-3.22-.135-.303-.54-1.523.105-3.176 0 0 1.005-.322 3.3 1.23.96-.267 1.98-.399 3-.405 1.02.006 2.04.138 3 .405 2.28-1.552 3.285-1.23 3.285-1.23.645 1.653.24 2.873.12 3.176.765.84 1.23 1.91 1.23 3.22 0 4.61-2.805 5.625-5.475 5.92.42.36.81 1.096.81 2.22 0 1.606-.015 2.896-.015 3.286 0 .315.21.69.825.57C20.565 22.092 24 17.592 24 12.297c0-6.627-5.373-12-12-12"/></svg>BestiaStudioDeveloper</a></div>
  </footer>
</div>

<div class="toast" id="toast"></div>

<div class="modal-bg" id="modalbg">
  <div class="modal">
    <h3 id="mtitle"></h3>
    <p id="mbody"></p>
    <div class="card-actions">
      <button class="btn-stop" id="mcancel">Cancelar</button>
      <button class="btn-go" id="mok">Confirmar</button>
    </div>
  </div>
</div>

<script>
const INITIAL = __INITIAL__;
let S = INITIAL, pending = null;
const $ = (id) => document.getElementById(id);
// Todo valor que venga del servidor (metadatos de model.json) se escapa antes
// de inyectarlo en innerHTML: sin esto un nombre con <script> ejecutaría JS.
const esc = (s) => String(s ?? "").replace(/[&<>"']/g,
  c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"})[c]);
// Duración/antigüedad legible para los tiempos de carga.
function fmtDur(s){
  s = Math.max(0, Math.round(s));
  if (s < 60) return s + " s";
  const m = Math.floor(s/60), r = s%60;
  return r ? `${m} min ${String(r).padStart(2,"0")} s` : `${m} min`;
}
function fmtAgo(s){
  s = Math.max(0, Math.round(s));
  if (s < 120) return fmtDur(s);
  const h = Math.floor(s/3600), m = Math.round((s%3600)/60);
  return h ? `${h} h${m ? ` ${m} min` : ""}` : `${m} min`;
}

function pill(s){ return `<span class="pill ${s.c}">${s.t}</span>`; }

// --- Sistema de vistas -------------------------------------------------------
// Cuatro presentaciones de los mismos modelos (menú «Vista» de la barra
// superior + pestaña «Vistas» con galería). La preferencia se guarda en el
// servidor (cmd=set_view → STATE_DIR/ui_view) y llega en S.view.
const VIEWS = [
  {id:"cards",   name:"Tarjetas",           short:"Tarjetas",  desc:"La vista de siempre: tarjetas completas con descripción, chips, tiempos de carga y unidad de almacenamiento. Cómoda con pocos modelos."},
  {id:"grouped", name:"Agrupada por motor", short:"Por motor", desc:"Las mismas tarjetas separadas en secciones plegables por motor (strata, ink2, m5n, mg, ds41). Ordena la pantalla cuando se acumulan modelos."},
  {id:"storage", name:"Agrupada por almacenamiento", short:"Por disco", desc:"Las mismas tarjetas separadas en secciones plegables por la unidad donde viven los pesos (NVMe, HDD, red). Ideal con modelos repartidos entre discos."},
  {id:"table",   name:"Tabla compacta",     short:"Tabla",     desc:"Una fila por modelo: estado, cuantización, chips y acciones. Muchísimos modelos sin apenas scroll."},
  {id:"mini",    name:"Mini",               short:"Mini",      desc:"Nombre, estado y botón por línea. Lo mínimo para cambiar de modelo en segundos."},
];
const ENGINE_META = INITIAL.engines_meta || {};
const ENGINE_LABELS = Object.fromEntries(Object.entries(ENGINE_META).map(([k, v]) => [k, v[0]]));
const ENGINE_ORDER = Object.keys(ENGINE_META);
const collapsedEngines = new Set();
let curTab = "modelos";

function stateOf(m){
  const e = S.engine || {};
  if (!m.ready) return {badge: pill({t:"falta setup", c:"p-warn"}), stt:"", dotc:"#39424f"};
  if (m.running && e.ok && e.loaded) return {badge: pill({t:"cargado", c:"p-on"}), stt:"running", dotc:"var(--accent)"};
  if (m.running) return {badge: pill({t:"cargando", c:"p-load"}), stt:"running", dotc:"var(--amber)"};
  return {badge: pill({t:"inactivo", c:"p-off"}), stt:"", dotc:"#39424f"};
}

function cardHTML(m){
  const {badge, stt} = stateOf(m);
  const chips = [...m.chips];
  if (m.model_name) chips.unshift(m.model_name);
  // unidad de almacenamiento donde vive el modelo (tooltip con la ruta real)
  const disk = (m.storage && (m.storage.dev || m.storage.label)) ?
    `<span class="chip disk" title="${esc(m.storage.path)} \u00b7 montado en ${esc(m.storage.mount)} (${esc(m.storage.fs)})">\ud83d\udcbe ${esc(m.storage.dev || m.storage.fs)} \u00b7 ${esc(m.storage.label)}</span>` : "";
  const dl = (!m.ready && m.progress_gb > 0 && m.size_gb) ?
    `<div class="dl">descargando ${m.progress_gb} / ${m.size_gb} GB<div class="dlbar"><i style="width:${(m.progress_gb/m.size_gb*100).toFixed(1)}%"></i></div></div>` : "";
  const go = m.ready ? `<button class="btn-go" data-model="${esc(m.id)}">Activar</button>` :
    `<button class="btn-go" disabled>Sin perfil</button>`;
  const stop = m.running ? `<button class="btn-stop">Detener</button>` : "";
  // "arranque": marca este modelo como el que se carga al reiniciar el servicio.
  const bootbtn = m.ready ? `<button class="btn-boot ${m.is_boot?"on":""}" data-boot="${esc(m.id)}">${m.is_boot?"\u2605 arranque":"arranque"}</button>` : "";
  // Tiempos de carga: en curso (con ETA si hay histórico) o última medida.
  let loadinfo = "";
  if (m.running && m.load_elapsed != null) {
    loadinfo = `<div class="loadinfo now">cargando hace ${fmtDur(m.load_elapsed)}` +
      (m.load_eta != null ? ` · quedan ~${fmtDur(m.load_eta)}` : "") + `</div>`;
  } else if (m.ready && m.last_load_dur != null) {
    loadinfo = `<div class="loadinfo">última carga: ${fmtDur(m.last_load_dur)} · hace ${fmtAgo((S.ts || Date.now()/1000) - m.last_load_ts)}</div>`;
  }
  return `<div class="card ${stt}"><div class="card-top"><div><div class="name">${esc(m.name)}</div>
    <div class="quant">${esc(m.quant)}</div></div>${badge}</div>
    <div class="desc">${esc(m.desc)}</div><div class="chips">${disk}${chips.map(c=>`<span class="chip">${esc(c)}</span>`).join("")}</div>
    ${loadinfo}${dl}<div class="card-actions">${go}${stop}${bootbtn}</div></div>`;
}

function visModels(){
  const es = S.engines;
  if (!es || !es.length) return S.models;
  const set = new Set(es);
  return S.models.filter(m => set.has(m.engine || "?"));
}

function groupedHTML(){
  const by = {};
  for (const m of visModels()) { const k = m.engine || "?"; (by[k] = by[k] || []).push(m); }
  const keys = ENGINE_ORDER.filter(k=>by[k])
    .concat(Object.keys(by).filter(k=>!ENGINE_ORDER.includes(k)).sort());
  return keys.map(k => {
    const off = collapsedEngines.has(k);
    return `<div class="gsec"><div class="ghead" data-gsec="${esc(k)}">${off?"&#9656;":"&#9662;"} ${esc(ENGINE_LABELS[k]||k)} <span class="cnt">(${by[k].length})</span></div>` +
      (off ? "" : `<div class="grid">${by[k].map(cardHTML).join("")}</div>`) + `</div>`;
  }).join("");
}

function storageKey(m){
  const st = m.storage || {};
  return (st.dev || st.fs || "?") + "@" + (st.mount || "?");
}
function storageRank(k){
  const dev = k.split("@")[0];
  if (dev.startsWith("nvme")) return 0;
  if (/^sd[a-z]/.test(dev)) return 1;
  if (dev.startsWith("cifs") || dev.startsWith("nfs")) return 2;
  return 3;
}
function storageGroupedHTML(){
  const by = {};
  for (const m of visModels()) { const k = storageKey(m); (by[k] = by[k] || []).push(m); }
  const stOf = k => { const m = S.models.find(x => storageKey(x) === k); return (m && m.storage) || {}; };
  const keys = Object.keys(by).sort((a,b) => storageRank(a) - storageRank(b) || a.localeCompare(b));
  return keys.map(k => {
    const off = collapsedEngines.has(k);
    const st = stOf(k);
    const head = "\ud83d\udcbe " + esc(st.label || st.fs || "?") +
      (st.mount ? " \u00b7 " + esc(st.mount) : "") + (st.dev ? " (" + esc(st.dev) + ")" : "");
    return `<div class="gsec"><div class="ghead" data-gsec="${esc(k)}">${off?"&#9656;":"&#9662;"} ${head} <span class="cnt">(${by[k].length})</span></div>` +
      (off ? "" : `<div class="grid">${by[k].map(cardHTML).join("")}</div>`) + `</div>`;
  }).join("");
}

function tableHTML(){
  const rows = visModels().map(m => {
    const {badge, stt} = stateOf(m);
    const chips = (m.chips||[]).slice(0,2).map(c=>`<span class="tchip">${esc(c)}</span>`).join("");
    const dchip = (m.storage && (m.storage.dev || m.storage.label)) ?
      `<span class="tchip disk" title="${esc(m.storage.path)}">\ud83d\udcbe ${esc(m.storage.dev || m.storage.fs)}</span>` : "";
    const go = m.ready ? `<button class="btn-go" data-model="${esc(m.id)}">Activar</button>` : `<button class="btn-go" disabled>Sin perfil</button>`;
    const stop = m.running ? `<button class="btn-stop">Detener</button>` : "";
    const boot = m.ready ? `<button class="btn-boot ${m.is_boot?"on":""}" data-boot="${esc(m.id)}" title="modelo de arranque">${m.is_boot?"\u2605":"\u2606"}</button>` : "";
    return `<tr class="${stt}"><td><div class="tname">${esc(m.name)}</div><div class="tquant">${esc(m.quant)}</div></td>` +
      `<td><span class="chip">${esc(m.engine||"?")}</span></td><td>${badge}</td><td>${dchip}${chips}</td>` +
      `<td style="text-align:right;color:var(--muted);white-space:nowrap">${m.size_gb?esc(m.size_gb)+" GB":"—"}</td>` +
      `<td><div class="tact">${go}${stop}${boot}</div></td></tr>`;
  }).join("");
  return `<table class="mtable"><thead><tr><th>Modelo</th><th>Motor</th><th>Estado</th><th>Chips</th><th style="text-align:right">Tamaño</th><th></th></tr></thead><tbody>${rows}</tbody></table>`;
}

function miniHTML(){
  return `<div class="miniwrap">` + visModels().map(m => {
    const {stt, dotc} = stateOf(m);
    const act = stt==="running" ? `<button class="btn-stop">Detener</button>`
      : m.ready ? `<button class="btn-go" data-model="${esc(m.id)}">Activar</button>`
      : `<button class="btn-go" disabled>Sin perfil</button>`;
    return `<div class="minirow ${stt}"><span class="pv-dot" style="background:${dotc}"></span>` +
      `<span class="mname">${esc(m.name)}</span><span class="meng">${esc(m.engine||"")} · ${esc(m.quant||"")}${m.storage && m.storage.dev ? ` \u00b7 \ud83d\udcbe ${esc(m.storage.dev)}` : ""}</span>` +
      `<span class="mact">${act}</span></div>`;
  }).join("") + `</div>`;
}

function renderModels(){
  const box = $("grid");
  const v = S.view || "cards";
  if (v === "table")       { box.className = ""; box.innerHTML = tableHTML(); }
  else if (v === "mini")   { box.className = ""; box.innerHTML = miniHTML(); }
  else if (v === "grouped"){ box.className = ""; box.innerHTML = groupedHTML(); }
  else if (v === "storage"){ box.className = ""; box.innerHTML = storageGroupedHTML(); }
  else                     { box.className = "grid"; box.innerHTML = visModels().map(cardHTML).join(""); }
}

// Pestaña «Vistas»: galería con una previsualización en vivo de cada vista.
function pvCard(m){
  return `<div class="pv-card ${m.running?"running":""}"><div class="name">${esc(m.name)}</div><div class="quant">${esc(m.quant||"")}</div></div>`;
}
function renderVistas(){
  const ms = S.models || [];
  const byEng = (k) => ms.filter(m=>(m.engine||"")===k);
  const row = (m, extra) => {
    const {dotc} = stateOf(m);
    return `<div class="pv-row"><span class="pv-dot" style="background:${dotc}"></span><b>${esc(m.name)}</b>` +
      `<span style="color:var(--muted);font-size:11px">${esc(m.engine||"")}</span>` +
      `<span style="color:var(--muted);font-size:11px">${esc(m.quant||"")}</span>` +
      (extra ? `<span style="margin-left:auto;font-size:11px;color:var(--accent)">${m.running?"Detener":"Activar"}</span>` : "") + `</div>`;
  };
  const prev = {
    cards: `<div class="pv-grid2">${ms.slice(0,4).map(pvCard).join("")}</div>`,
    grouped: `<div class="pv-gh">${esc(ENGINE_LABELS.strata)} (${byEng("strata").length})</div>` +
      `<div class="pv-grid2">${byEng("strata").slice(0,2).map(pvCard).join("")}</div>` +
      `<div class="pv-gh">${esc(ENGINE_LABELS.ink2)} (${byEng("ink2").length})</div>` +
      (byEng("ink2")[0] ? pvCard(byEng("ink2")[0]) : ""),
    storage: (() => {
      const by = {}; for (const m of ms) { const k = storageKey(m); (by[k] = by[k] || []).push(m); }
      return Object.keys(by).sort((a,b)=>storageRank(a)-storageRank(b)).slice(0,2).map(k => {
        const st = (by[k][0] || {}).storage || {};
        return `<div class="pv-gh">\ud83d\udcbe ${esc(st.label || k)} (${by[k].length})</div>` +
          `<div class="pv-grid2">${by[k].slice(0,2).map(pvCard).join("")}</div>`;
      }).join("");
    })(),
    table: ms.slice(0,5).map(m=>row(m,true)).join(""),
    mini: ms.slice(0,5).map(m=>row(m,false)).join(""),
  };
  const cur = S.view || "cards";
  $("vgallery").innerHTML = VIEWS.map(v => `<div class="vpanel ${v.id===cur?"cur":""}">` +
    `<div class="vhead"><b>${v.name}</b>${v.id===cur?'<span class="pill p-on">en uso</span>':""}` +
    `<button class="btn-go vuse" data-useview="${v.id}">Usar esta vista</button></div>` +
    `<div class="vdesc">${v.desc}</div><div class="vprev">${prev[v.id]||""}</div></div>`).join("");
}

async function setView(v){
  S.view = v;
  renderModels();
  if (curTab === "vistas") renderVistas();
  try { await fetch("/action", {method:"POST",
    body:new URLSearchParams({cmd:"set_view", view:v})}); } catch(e){}
}
function showTab(t){
  curTab = t;
  $("tab-modelos").style.display = t==="modelos" ? "" : "none";
  $("tab-vistas").style.display = t==="vistas" ? "" : "none";
  $("tab-ajustes").style.display = t==="ajustes" ? "" : "none";
  for (const b of document.querySelectorAll("#tabs .tab"))
    b.classList.toggle("on", b.dataset.tab === t);
  if (t === "vistas") renderVistas();
  if (t === "ajustes") renderAjustes();
}

// Pestaña Ajustes: apariencia (vista + motores visibles), arranque y
// ventiladores BMC. Las filas de ventilador dependen del estado vivo (S.fans)
// y la lista de motores de los modelos, así que se pintan aquí, no en el HTML.
function renderAjustes(){
  const v = S.view || "cards";
  $("viewsel2").innerHTML = VIEWS.map(x =>
    `<option value="${x.id}"${x.id === v ? " selected" : ""}>${esc(x.name)}</option>`).join("");
  // Motores visibles: registro canónico (ENGINE_META, en su orden) + cualquier
  // motor fuera de él; sin selección = todos. Etiqueta con el modelo entre paréntesis.
  const engs = Object.keys(ENGINE_META);
  for (const m of S.models) { const e = m.engine || "?"; if (e && !engs.includes(e)) engs.push(e); }
  const vis = new Set((S.engines && S.engines.length) ? S.engines : engs);
  $("engchkbox").innerHTML = engs.map(e => {
    const meta = ENGINE_META[e];
    const lab = meta ? `${meta[0]} (${meta[1]})` : (ENGINE_LABELS[e] || e);
    return `<label title="id: ${esc(e)}"><input type="checkbox" class="engchk" value="${esc(e)}"${vis.has(e) ? " checked" : ""}> ${esc(lab)}</label>`;
  }).join("");
  // Modelo de arranque
  const ready = S.models.filter(m => m.ready);
  $("bootsel").innerHTML = ready.map(m =>
    `<option value="${esc(m.id)}"${m.id === S.boot_model ? " selected" : ""}>${esc(m.name || m.id)}</option>`).join("");
  // Ventiladores BMC: maestro, modo legado y ventana nocturna
  const F = S.fans || {};
  $("fanmaster").value = String(F.cfg && F.cfg.enabled === false ? "0" : "1");
  const mn = (F.mode_name || "").toLowerCase();
  $("fanmode").value = mn.includes("optimal") ? "optimal"
    : mn.includes("standard") ? "standard" : mn.includes("full") ? "full" : "auto";
  const nt = F.night || {};
  $("nightstart").value = nt.start || "22:00";
  $("nightend").value = nt.end || "08:00";
  $("nightcap").value = ["optimal", "standard", "full"].includes(nt.cap) ? nt.cap : "standard";
  // Filas por slot conectado (mismo markup que tenía la tarjeta del topbar)
  const conns = (F.zones || []).map(z => z.name);
  const zoneRpm = c => { const z = (F.zones || []).find(x => x.name === c); return z ? z.rpm : null; };
  const TGT = [["auto", "Auto (GPU)"], ["autocpu", "Auto (CPU)"], ["30", "30%"], ["50", "50%"], ["75", "75%"], ["100", "100%"]];
  const live = (F.slots || []).map((s, i) => ({ s, i })).filter(x => zoneRpm(x.s.connector) != null);
  $("fanrows").innerHTML = live.map(({ s, i }) => {
    const tg = String(s.target ?? "auto");
    const r = zoneRpm(s.connector);
    return `<div class="srow" style="margin-top:6px">
      <select class="viewsel fanslot" data-i="${i}" data-f="connector" title="conector de placa que sigue esta línea">${(conns.length ? conns : ["FAN 1", "FAN 2", "FAN 3", "FAN 4", "FAN A"]).map(c => `<option${c === s.connector ? " selected" : ""}>${c}</option>`).join("")}</select>
      <span class="vrpm" title="RPM de ${s.connector}">${r != null ? r + " RPM" : "—"}</span>
      <select class="viewsel fanslot" data-i="${i}" data-f="target" title="objetivo: Auto = curva por temp de GPU; Auto (CPU) = curva por temp de CPU; el fijo fija el modo BMC más próximo (30%→Optimal, 50/75%→Standard, 100%→Full)">${TGT.map(([vv, l]) => `<option value="${vv}"${tg === vv ? " selected" : ""}>${l}</option>`).join("")}</select>
    </div>`;
  }).join("") || `<div class="sethint">sin ventiladores conectados</div>`;
}

function render(){
  // Línea superior: load/uptime + modelo en ejecución (o de arranque) + API y,
  // pegado a la derecha, el selector de vista (sustituye a la tarjeta VISTA).
  $("hostline").innerHTML =
    `${S.load ?? "?"} load · ${S.uptime_h ?? "?"} h uptime`
    + ` · <span class="k">MODELO</span> ${esc(S.active || S.boot_model || "\u2014")}`
    + ` · <span class="k">API</span> :8080`;

  const mem = S.mem || {};
  const cpu = S.cpu || {};
  const N = S.net || {};
  const nrate = (v) => v != null ? v.toFixed(1) : "—";
  const nspd = N.speed_mbps != null
    ? (N.speed_mbps >= 1000 ? `${N.speed_mbps / 1000} Gb/s` : `${N.speed_mbps} Mb/s`) : "";
  // Tarjeta principal: CPU+RAM+cache en UNA línea, las GPU debajo y la RED al
  // final (enlace + bajada/subida). Valores con caja de ancho fijo (anti-jitter).
  let top = `<div class="stat stat2">
    <div class="srow"><span class="k">CPU</span> <span class="vcpu">${cpu.usage != null ? cpu.usage.toFixed(0) + "%" : "—"}${cpu.temp != null ? ` · <b>${cpu.temp.toFixed(0)}°C</b>` : ""}</span> <span class="k">RAM</span> <span class="vram2">${mem.used ?? "?"}/${mem.total ?? "?"} GB</span> <span class="k">CACHE</span> <span class="vcache">${mem.cached ?? "?"} GB</span></div>`;
  const gs = S.gpus || [];
  top += gs.length ? gs.map(g => {
    const hot = g.util > 50 || (g.temp ?? 0) > 75;
    const crit = (g.temp ?? 0) > 85;
    const nm = g.short || "GPU";
    return `<div class="srow"><div class="dot ${crit?'crit':hot?'hot':''}"></div> <span title="${g.name ?? nm} #${g.index}">${nm} #${g.index}</span>
      <span class="vram">${(g.used/1024).toFixed(1)}/${(g.total/1024).toFixed(0)} GB</span>
      <span class="vutil">${g.util.toFixed(0)}%</span>
      <span class="vwatt">${g.power.toFixed(0)}W</span>
      <span class="vtemp">${g.temp!=null?`<b>${g.temp.toFixed(0)}°C</b>`:"—"}</span></div>`;
  }).join("") : `<div class="srow"><span class="k">GPU</span> —</div>`;
  // RED al final de la tarjeta: enlace (velocidad negociada) + bajada (RX) / subida (TX).
  top += `<div class="srow" title="Interfaz ${esc(N.iface || "—")}${N.operstate && N.operstate !== "up" ? " · " + N.operstate : ""} · bajada = RX, subida = TX (MB/s), ventana ~5 s.">
    <span class="k">RED</span> <span>${nspd || "—"}</span> ↓ <span class="vnet">${nrate(N.rx_mbs)} MB/s</span> ↑ <span class="vnet">${nrate(N.tx_mbs)} MB/s</span></div>`;
  top += `</div>`;
  // Resumen compacto de ventiladores: modo efectivo + RPM en vivo. El control
  // (maestro, modo, slots, nocturno) vive en la pestaña Ajustes; click para ir.
  const F = S.fans || {};
  const rpmSum = (F.zones || []).map(z => `${z.name}: ${z.rpm != null ? z.rpm : "—"}`).join(" · ");
  top += `<div class="stat stat2" id="fansum" title="Click: control de ventiladores en Ajustes" style="cursor:pointer">
    <div class="srow"><span class="k">VENTILADORES</span> <span>${esc(F.mode_name || "—")}</span> · <span class="vrpm">${rpmSum || "—"}</span></div>
  </div>`;
  $("topbar").innerHTML = top;

  renderModels();
  if (curTab === "vistas") renderVistas();
  if (curTab === "ajustes") renderAjustes();

  renderBackups();
  $("logname").textContent = S.active || "—";
  const el = $("log"); const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
  el.textContent = S.log || "(sin log)";
  if (document.getElementById("autoscroll").checked && atBottom) el.scrollTop = el.scrollHeight;
}

function toast(msg){
  const t = $("toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(t._h); t._h = setTimeout(()=>t.classList.remove("show"), 6000);
}

function askStart(id){
  const m = S.models.find(x=>x.id===id); const cur = S.active;
  $("mtitle").textContent = `Activar ${m.name}`;
  const est = m.last_load_dur != null
    ? `Última carga medida: <b>${fmtDur(m.last_load_dur)}</b>.`
    : "Carga: ~1 min si la cache RAM está caliente, hasta ~10 min tras un reboot.";
  $("mbody").innerHTML = (cur ? `Se detendrá <b>${esc(cur)}</b> y el API (:8080) quedará fuera unos minutos.<br>` : "")
    + est;
  pending = ()=>doAction({cmd:"start", model:id});
  $("modalbg").classList.add("open");
}
function askStop(){
  $("mtitle").textContent = `Detener ${S.active || "el motor"}`;
  $("mbody").textContent = "El API (:8080) dejará de responder hasta que se active un modelo.";
  pending = ()=>doAction({cmd:"stop"});
  $("modalbg").classList.add("open");
}

function renderBackups(){
  const B = S.backups || {}, j = B.job || {};
  $("bkdir").textContent = B.dir || "—";
  $("bkkeep").textContent = B.keep > 0 ? B.keep : "todos";
  const jEl = $("bkjob"), eEl = $("bkerr");
  if (j.running) {
    jEl.style.display = "block";
    jEl.textContent = `\u23f3 ${j.phase || "trabajando"}${j.started ? " · " + fmtAgo(S.ts - j.started) : ""}…`;
  } else { jEl.style.display = "none"; }
  if (j.error && !j.running) { eEl.style.display = "block"; eEl.textContent = "último job falló: " + j.error; }
  else { eEl.style.display = "none"; }
  $("bknew").disabled = !!j.running;
  const list = B.list || [];
  $("bklist").innerHTML = list.length ? list.map(b => {
    const ago = b.created ? fmtAgo(S.ts - new Date(b.created).getTime()/1000) : "";
    return `<div class="bkrow"><span class="bkname">${esc(b.id)}</span>
      <span class="bkmeta">${b.size_mb} MB · engine ${esc(b.engine_head || "?")}${ago ? " · " + ago : ""}</span>
      <span class="bkbtns">
        <button class="btn-stop" data-bkrestore="${esc(b.id)}"${b.has_data ? "" : " disabled"}>Restaurar</button>
        <button class="btn-boot" data-bkdel="${esc(b.id)}">Borrar</button>
      </span></div>`;
  }).join("") : `<div class="bkrow"><span class="bkmeta">Aún no hay backups — «Crear backup» comprime el stack de trabajo completo (engine, strata, venv, perfiles).</span></div>`;
}
function askRestore(id){
  $("mtitle").textContent = `Restaurar ${id}`;
  $("mbody").innerHTML = `Se <b>detendrá</b> el motor activo (las chats en curso se pierden) y se <b>sobrescribirán</b> los árboles con el backup: engine, strata, venv y perfiles.<br>Esta web sigue viva con su código en memoria; el código nuevo rige en el próximo reinicio del servicio.`;
  pending = ()=>doAction({cmd:"restore", backup:id, confirm:"yes"});
  $("modalbg").classList.add("open");
}
function askDelete(id){
  $("mtitle").textContent = `Borrar ${id}`;
  $("mbody").textContent = "Se elimina el backup y su archive permanentemente.";
  pending = ()=>doAction({cmd:"delete_backup", backup:id});
  $("modalbg").classList.add("open");
}
$("mcancel").onclick = ()=>{ $("modalbg").classList.remove("open"); pending=null; };
$("modalbg").onclick = (ev)=>{ if(ev.target.id==="modalbg"){ $("modalbg").classList.remove("open"); pending=null; } };
$("mok").onclick = ()=>{ $("modalbg").classList.remove("open"); const p=pending; pending=null; if(p) p(); };

async function doAction(form){
  toast("enviando…");
  try {
    const r = await fetch("/action", {method:"POST",
      body:new URLSearchParams(form), headers:{"Content-Type":"application/x-www-form-urlencoded"}});
    const j = await r.json(); toast(j.message || "ok");
  } catch(e){ toast("error: "+e.message); }
  refresh(); setTimeout(refresh, 4000);
}

async function refresh(){
  try { const r = await fetch("/api/state");
        if (r.status === 401) { location.href = "/"; return; }
        S = await r.json();
        if (S.message) toast(S.message);
        render(); } catch(e){}
}

// Delegación de eventos: los botones llevan el id del modelo en data-model
// (nunca dentro de un string de JS inline), así no hay inyección por nombre.
$("grid").addEventListener("click", (ev) => {
  const g = ev.target.closest("[data-gsec]");
  if (g) {
    const k = g.dataset.gsec;
    if (collapsedEngines.has(k)) collapsedEngines.delete(k); else collapsedEngines.add(k);
    renderModels();
    return;
  }
  const b = ev.target.closest("button");
  if (!b || b.disabled) return;
  if (b.dataset.model) askStart(b.dataset.model);
  else if (b.dataset.boot) doAction({cmd:"set_boot", model:b.dataset.boot});
  else if (b.classList.contains("btn-stop")) askStop();
});

// Pestañas Modelos/Vistas, galería de vistas y selector de vista.
$("tabs").addEventListener("click", (ev) => {
  const b = ev.target.closest(".tab"); if (b) showTab(b.dataset.tab);
});
$("vgallery").addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-useview]");
  if (b) { setView(b.dataset.useview); showTab("modelos"); }
});
$("topbar").addEventListener("change", (ev) => {
  if (ev.target.id === "viewsel") setView(ev.target.value);
  else if (ev.target.classList.contains("fanslot")) {
    const i = ev.target.dataset.i, f = ev.target.dataset.f;
    doAction(f === "connector" ? {cmd: "set_fan_slot", index: i, connector: ev.target.value}
                               : {cmd: "set_fan_slot", index: i, target: ev.target.value});
  }
});
// El selector de vista vive en la pestaña Ajustes (#viewsel2).
$("hostline").addEventListener("change", (ev) => {
  if (ev.target.id === "viewsel") setView(ev.target.value);
});
$("topbar").addEventListener("click", (ev) => {
  if (ev.target.closest("#fansum")) showTab("ajustes");
});
// Pestaña Ajustes: vista, motores visibles, arranque, ventiladores y nocturno.
$("tab-ajustes").addEventListener("change", (ev) => {
  const t = ev.target;
  if (t.id === "viewsel2") setView(t.value);
  else if (t.id === "bootsel") doAction({cmd:"set_boot", model:t.value});
  else if (t.id === "fanmaster") doAction({cmd:"set_fan", fan_enabled:t.value});
  else if (t.id === "fanmode") doAction({cmd:"set_fan", fan_mode:t.value});
  else if (t.classList.contains("nightf"))
    doAction({cmd:"set_fan", fan_night_start:$("nightstart").value,
              fan_night_end:$("nightend").value, fan_night_cap:$("nightcap").value});
  else if (t.classList.contains("fanslot")) {
    const i = t.dataset.i, f = t.dataset.f;
    doAction(f === "connector" ? {cmd:"set_fan_slot", index:i, connector:t.value}
                               : {cmd:"set_fan_slot", index:i, target:t.value});
  } else if (t.classList.contains("engchk")) {
    const es = [...document.querySelectorAll(".engchk:checked")].map(x => x.value);
    doAction({cmd:"set_engines", engines:es.join(",")});
  }
});

// Panel de backups: crear + restaurar/borrar por backup (con modal).
$("bknew").onclick = ()=>doAction({cmd:"backup"});
$("bklist").addEventListener("click", (ev) => {
  const b = ev.target.closest("button");
  if (!b || b.disabled) return;
  if (b.dataset.bkrestore) askRestore(b.dataset.bkrestore);
  else if (b.dataset.bkdel) askDelete(b.dataset.bkdel);
});

render(); setInterval(refresh, 5000);
</script>
<noscript><p style="padding:20px;color:#e8edf4">Esta UI necesita JavaScript. Backend: modelctl.sh (start|stop).</p></noscript>
</body>
</html>"""


LOGIN_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Model Switcher</title></head>
<body style="font:15px sans-serif;background:#0b0e13;color:#e8edf4;padding:40px">
<h3>Scream P100 · Model Switcher — acceso protegido</h3>
<form method="get" action="/">
<input type="password" name="t" placeholder="UI_TOKEN" style="padding:6px;border-radius:6px">
<button style="padding:6px 14px;border-radius:6px">Entrar</button>
</form>
<p style="color:#8b96a5;font-size:12px">O añade <code>?t=&lt;token&gt;</code> a la URL.
La sesión se guarda en una cookie HttpOnly.</p>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, ctype, body):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cookie_ok(self):
        for part in self.headers.get("Cookie", "").split(";"):
            if part.strip() == f"switcher_token={UI_TOKEN}":
                return True
        return False

    def _authorized(self):
        """Sin UI_TOKEN configurado no hay auth (solo tiene sentido en loopback)."""
        if not UI_TOKEN:
            return True
        if self.headers.get("X-UI-Token") == UI_TOKEN:
            return True
        return self._cookie_ok()

    def _query_token(self):
        qs = self.path.split("?")[1] if "?" in self.path else ""
        return parse_qs(qs).get("t", [""])[0]

    def do_GET(self):
        path = self.path.split("?")[0]
        if UI_TOKEN and not self._authorized():
            if path == "/" and self._query_token() == UI_TOKEN:
                # Token correcto en la URL: fijar cookie de sesión y redirigir.
                self.send_response(302)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie",
                                 f"switcher_token={UI_TOKEN}; Path=/; HttpOnly; SameSite=Lax")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(401, "text/html; charset=utf-8", LOGIN_HTML.encode("utf-8"))
            return
        if path == "/api/state":
            self._send(200, "application/json; charset=utf-8",
                       json.dumps(build_state()).encode())
        elif path in ("/", "/index.html"):
            body = HTML.replace("__INITIAL__", json.dumps(build_state()).replace("</", "<\\/")).encode("utf-8")
            self._send(200, "text/html; charset=utf-8", body)
        else:
            self._send(404, "text/plain", b"not found")

    def do_POST(self):
        if self.path.split("?")[0] != "/action":
            self._send(404, "text/plain", b"not found")
            return
        if not self._authorized():
            self._send(401, "application/json; charset=utf-8",
                       json.dumps({"ok": False, "message": "no autorizado"}).encode())
            return
        # CSRF: si el navegador envía Origin/Referer, su host debe coincidir
        # con el Host al que respondemos (el Referer lleva ruta, urlparse lo
        # deja limpio).
        origin = self.headers.get("Origin") or self.headers.get("Referer") or ""
        host = self.headers.get("Host", "")
        if origin and host:
            if urlparse(origin).netloc != host:
                self._send(403, "application/json; charset=utf-8",
                           json.dumps({"ok": False, "message": "origen no permitido"}).encode())
                return
        length = int(self.headers.get("Content-Length", "0"))
        data = parse_qs(self.rfile.read(length).decode("utf-8", errors="replace"))
        cmd = data.get("cmd", [""])[0]
        model = data.get("model", [""])[0]
        known = {m["id"] for m in discover_models()}
        if cmd == "stop":
            _, out = run_ctl("stop")
            set_message(f"modelo detenido — {out}")
        elif cmd == "start" and model in known:
            # Hora exacta de inicio para medir la duración de la carga.
            with _PLOCK:
                _PEND["model"], _PEND["t"] = model, time.time()
            _, out = run_ctl("start", model)
            set_message(f"{out} (la carga tarda ~1 min en cache caliente)")
        elif cmd == "set_boot" and model in known:
            if write_boot_model(model):
                set_message(f"modelo de arranque: {model}")
            else:
                set_message("no se pudo guardar el modelo de arranque")
        elif cmd == "set_view":
            v = data.get("view", [""])[0]
            if write_ui_view(v):
                set_message(f"vista: {v}")
            else:
                set_message("vista no válida")
        elif cmd == "set_engines":
            raw = (data.get("engines", [""])[0] or "").replace("\n", ",")
            es = [e.strip() for e in raw.split(",") if e.strip()]
            if write_ui_engines(es):
                set_message(f"motores visibles: {', '.join(es) or 'todos'}")
            else:
                set_message("no se pudieron guardar los motores visibles")
        elif cmd == "set_fan":
            _ok, msg = fan_set_action(data)
            set_message(msg)
        elif cmd == "set_fan_slot":
            _ok, msg = fan_set_slot(data)
            set_message(msg)
        elif cmd == "backup":
            if start_backup_job():
                set_message("backup iniciado — tarda ~1 min")
            else:
                set_message("ya hay un job en curso")
        elif cmd == "restore":
            bid = data.get("backup", [""])[0]
            if data.get("confirm", [""])[0] != "yes":
                set_message("restaurar requiere confirm=yes")
            elif start_restore_job(bid):
                set_message(f"restaurando {bid} — el motor se reiniciará")
            else:
                set_message("ya hay un job en curso")
        elif cmd == "delete_backup":
            bid = data.get("backup", [""])[0]
            if _job_busy():
                set_message("ya hay un job en curso")
            elif delete_backup(bid):
                set_message(f"backup {bid} borrado")
            else:
                set_message("backup no encontrado o id inválido")
        else:
            set_message("Acción no válida")
        self._send(200, "application/json; charset=utf-8",
                   json.dumps({"ok": True, "message": take_message() or "ok"}).encode())

    def log_message(self, format, *args):
        return


if __name__ == "__main__":
    if (BIND_HOST not in ("127.0.0.1", "localhost", "::1")
            and not UI_TOKEN and not UI_NO_AUTH):
        raise SystemExit(
            "BIND_HOST no es loopback: define UI_TOKEN (clave larga y aleatoria, "
            "p.ej. `openssl rand -hex 24`) para autenticar la web, o usa "
            "BIND_HOST=127.0.0.1. (Excepción explícita: UI_NO_AUTH=1.)")
    # Ventiladores BMC: el daemon arranca y (primer ciclo inmediato) re-aplica
    # el modo que toque — % fijo de los slots o curva por temp de GPUs.
    threading.Thread(target=fan_daemon, daemon=True).start()
    server = ThreadingHTTPServer((BIND_HOST, UI_PORT), Handler)
    if UI_TOKEN:
        auth = " · protegida con token"
    elif BIND_HOST in ("127.0.0.1", "localhost", "::1"):
        auth = " · sin auth (solo loopback)"
    else:
        auth = " · AVISO: expuesta SIN autenticacion en la LAN (UI_NO_AUTH=1)"
    print(f"Web switcher en http://{BIND_HOST}:{UI_PORT}" + auth)
    server.serve_forever()
