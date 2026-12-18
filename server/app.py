import os
import re
import json
import math
import base64
import bisect
import logging
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from flask import Flask, jsonify, render_template_string, request, send_file, Response
import paho.mqtt.client as mqtt

app = Flask(__name__)
logging.getLogger("werkzeug").setLevel(logging.WARNING)


def round_text(text, digits=2):
    """Округляет все дробные числа в строке: '20.99874 °C' -> '21.00 °C'."""
    return re.sub(r"-?\d+\.\d+", lambda m: f"{float(m.group()):.{digits}f}", str(text))


def node_hex(num):
    """Номер ноды из JSON ("from") -> привычный вид !a1b2c3d4."""
    return f"!{int(num) & 0xffffffff:08x}"


def show(value, unit="", digits=None):
    if value is None:
        return "—"
    if digits is not None:
        value = f"{float(value):.{digits}f}"
    return f"{value}{unit}"


def fmt_size(num_bytes):
    """Байты -> читаемый вид: 1536 -> '1.5 КБ'."""
    value = float(num_bytes)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ТБ"


def save_json(path, data):
    """Атомарная запись (tmp + rename), чтобы файл не побился при потере питания."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as e:
        print(f"Save error {path}: {e}", flush=True)


def read_cpu_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", "r") as f:
            return int(f.read().strip()) / 1000
    except (OSError, ValueError):
        return None


def read_cpu_times():
    """(idle, total) из /proc/stat — для расчёта загрузки CPU."""
    try:
        with open("/proc/stat", "r") as f:
            values = [int(x) for x in f.readline().split()[1:9]]
        return values[3] + values[4], sum(values)
    except (OSError, ValueError, IndexError):
        return None


def memory_info():
    """(использовано, всего) байт; использовано = всего - доступно."""
    try:
        info = {}
        with open("/proc/meminfo", "r") as f:
            for line in f:
                key, _, rest = line.partition(":")
                if key in ("MemTotal", "MemAvailable"):
                    info[key] = int(rest.split()[0]) * 1024
        return info["MemTotal"] - info["MemAvailable"], info["MemTotal"]
    except (OSError, KeyError, ValueError, IndexError):
        return None


def disk_info(path="/"):
    """(вільно, всього) байт для microSD (корінь файлової системи)."""
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return (free, total) if total > 0 else None


def read_load_swap():
    """Load Average (1/5/15 хв) та використання Swap/zram."""
    try:
        with open("/proc/loadavg", "r") as f:
            parts = f.read().split()
        l1, l5, l15 = float(parts[0]), float(parts[1]), float(parts[2])
        sw = {}
        with open("/proc/meminfo", "r") as f:
            for line in f:
                key, _, rest = line.partition(":")
                if key in ("SwapTotal", "SwapFree"):
                    sw[key] = int(rest.split()[0]) * 1024
        sw_total = sw.get("SwapTotal", 0)
        sw_free = sw.get("SwapFree", 0)
        return {
            "l1": l1, "l5": l5, "l15": l15,
            "swap_used": max(0, sw_total - sw_free),
            "swap_total": sw_total,
        }
    except (OSError, ValueError, IndexError):
        return None


_backup_cache = {"time": 0, "text": None}


def last_backup_text():
    """Час останнього бекапу Backblaze B2 з /var/log/rpi-backup.log (кеш 300 с)."""
    now = time.time()
    if now - _backup_cache["time"] < 300 and _backup_cache["time"] > 0:
        return _backup_cache["text"]
    text = None
    log_path = "/var/log/rpi-backup.log"
    try:
        if os.path.isfile(log_path):
            text = time.strftime("%d.%m %H:%M", time.localtime(os.path.getmtime(log_path)))
    except OSError:
        text = None
    _backup_cache["time"] = now
    _backup_cache["text"] = text
    return text


def read_wifi():
    """(інтерфейс, рівень сигналу dBm) з /proc/net/wireless або None."""
    try:
        with open("/proc/net/wireless", "r") as f:
            lines = f.readlines()[2:]
    except OSError:
        return None
    for line in lines:
        name, _, rest = line.partition(":")
        fields = rest.split()
        try:
            level = float(fields[2].rstrip("."))
        except (IndexError, ValueError):
            continue
        if level < 0:
            return name.strip(), level
    return None


def uptime_text():
    try:
        with open("/proc/uptime", "r") as f:
            seconds = int(float(f.read().split()[0]))
    except (OSError, ValueError, IndexError):
        return "Недоступно"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    parts = []
    if days:
        parts.append(f"{days} д")
    if days or hours:
        parts.append(f"{hours} год")
    parts.append(f"{rest // 60} хв")
    return " ".join(parts)


_service_cache = {}
_ygg_cache = {"time": 0, "info": None}
_rns_cache = {"time": 0, "info": None}
_rns_ver_cache = {"time": 0, "ver": None}
_ygg_ver_cache = {"time": 0, "ver": None}
_power_cache = {"time": 0, "info": None}


def service_state(unit):
    """Стан systemd-сервісу, кеш на 10 секунд."""
    now = time.time()
    cached = _service_cache.get(unit)
    if cached and now - cached[0] < 10:
        return cached[1]
    try:
        result = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True, text=True, timeout=3
        )
        state = result.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        state = "Недоступно"
    _service_cache[unit] = (now, state)
    return state


def yggdrasil_info():
    """Статус пірів Yggdrasil через yggdrasilctl -json getPeers (кеш 15 с)."""
    now = time.time()
    if _ygg_cache["info"] is not None and now - _ygg_cache["time"] < 15:
        return _ygg_cache["info"]
    try:
        res = subprocess.run(
            ["yggdrasilctl", "-json", "getPeers"],
            capture_output=True, text=True, timeout=3
        )
        data = json.loads(res.stdout)
        peers = data.get("peers") or []
        up_peers = [p for p in peers if p.get("up")]
        lats = [p.get("latency", 0) / 1e6 for p in up_peers if p.get("latency", 0) > 0]
        min_lat = min(lats) if lats else None
        rx = sum(p.get("bytes_recvd", 0) for p in peers)
        tx = sum(p.get("bytes_sent", 0) for p in peers)
        info = {
            "up": len(up_peers),
            "total": len(peers),
            "min_lat": min_lat,
            "rx": rx,
            "tx": tx
        }
    except Exception:
        info = None
    _ygg_cache["time"] = now
    _ygg_cache["info"] = info
    return info


def rns_info():
    """Інтерфейси, маршрути, клієнти, RNode LoRa та трафік Reticulum (кеш 15 с)."""
    now = time.time()
    if _rns_cache["info"] is not None and now - _rns_cache["time"] < 15:
        return _rns_cache["info"]
    try:
        res = subprocess.run(
            ["/home/example/.local/bin/rnstatus", "-j"],
            capture_output=True, text=True, timeout=4
        )
        data = json.loads(res.stdout)
        ifaces = [
            i for i in data.get("interfaces", [])
            if not str(i.get("name", "")).startswith("Shared Instance")
            and i.get("type") != "LocalClientInterface"
        ]
        up_ifaces = [i for i in ifaces if i.get("status")]
        ygg_up = [i for i in up_ifaces if "yggdrasil" in str(i.get("name", "")).lower()]
        rxb = sum(i.get("rxb", 0) for i in ifaces)
        txb = sum(i.get("txb", 0) for i in ifaces)
        tcp_clients = sum(
            int(i.get("clients") or 0) for i in ifaces
            if i.get("type") == "TCPServerInterface"
        )
        rnodes = [i for i in ifaces if i.get("type") == "RNodeInterface"]
        rn_pick = next((r for r in rnodes if r.get("status")), rnodes[0] if rnodes else None)
        rnode = None
        if rn_pick:
            rnode = {
                "name": rn_pick.get("short_name") or "RNode",
                "up": bool(rn_pick.get("status")),
                "freq": rn_pick.get("frequency"),
                "air_s": rn_pick.get("airtime_short"),
                "air_l": rn_pick.get("airtime_long"),
                "ch_l": rn_pick.get("channel_load_long"),
                "noise": rn_pick.get("noise_floor"),
                "cpu_temp": rn_pick.get("cpu_temp"),
                "bat": rn_pick.get("battery_percent"),
                "bat_state": rn_pick.get("battery_state"),
                "queue": rn_pick.get("announce_queue"),
            }
        info = {
            "up": len(up_ifaces),
            "total": len(ifaces),
            "ygg_up": len(ygg_up),
            "rx": rxb,
            "tx": txb,
            "tpcount": data.get("tpcount"),
            "actpcount": data.get("actpcount"),
            "alinks": data.get("alinks"),
            "tcp_clients": tcp_clients,
            "rnode": rnode,
        }
    except Exception:
        info = None
    _rns_cache["time"] = now
    _rns_cache["info"] = info
    return info


def read_power_status():
    """Статус живлення та тротлінгу Pi через vcgencmd get_throttled (кеш 60 с)."""
    now = time.time()
    if _power_cache["info"] is not None and now - _power_cache["time"] < 60:
        return _power_cache["info"]
    info = None
    try:
        res = subprocess.run(
            ["vcgencmd", "get_throttled"],
            capture_output=True, text=True, timeout=3
        )
        m = re.search(r"0x([0-9a-fA-F]+)", res.stdout or "")
        if m:
            flags = int(m.group(1), 16)
            active_uv = bool(flags & 0x1)
            active_th = bool(flags & 0x4)
            past_uv = bool(flags & 0x10000)
            past_th = bool(flags & 0x40000)
            if active_uv:
                text, color = "⚡ Просідання 5V ЗАРАЗ!", RED
            elif active_th:
                text, color = "🔥 Тротлінг CPU ЗАРАЗ!", RED
            elif past_uv:
                text, color = "⚠️ Було просідання 5V", YELLOW
            elif past_th:
                text, color = "⚠️ Був тротлінг CPU", YELLOW
            elif flags == 0:
                text, color = "Норма (5V стабільно)", GREEN
            else:
                text, color = f"Прапор 0x{flags:x}", YELLOW
            info = {
                "flags": flags,
                "active_uv": active_uv,
                "active_th": active_th,
                "past_uv": past_uv,
                "text": text,
                "color": color,
            }
    except Exception:
        info = None
    _power_cache["time"] = now
    _power_cache["info"] = info
    return info


def rns_version():
    """Версія встановленого Reticulum rnsd (кеш 60 с)."""
    now = time.time()
    if _rns_ver_cache["ver"] is not None and now - _rns_ver_cache["time"] < 60:
        return _rns_ver_cache["ver"]
    ver = None
    try:
        res = subprocess.run(
            ["/home/example/.local/bin/rnsd", "--version"],
            capture_output=True, text=True, timeout=3
        )
        out = (res.stdout or res.stderr or "").strip()
        if out:
            ver = out.split()[-1]
    except Exception:
        ver = None
    _rns_ver_cache["time"] = now
    _rns_ver_cache["ver"] = ver
    return ver


def ygg_version():
    """Версія встановленого Yggdrasil (кеш 60 с)."""
    now = time.time()
    if _ygg_ver_cache["ver"] is not None and now - _ygg_ver_cache["time"] < 60:
        return _ygg_ver_cache["ver"]
    ver = None
    try:
        res = subprocess.run(
            ["/usr/bin/yggdrasil", "-version"],
            capture_output=True, text=True, timeout=3
        )
        for line in (res.stdout or res.stderr or "").splitlines():
            if "version" in line.lower() and ":" in line:
                ver = line.split(":", 1)[1].strip()
                break
    except Exception:
        ver = None
    _ygg_ver_cache["time"] = now
    _ygg_ver_cache["ver"] = ver
    return ver


# ---------- погода: розрахунки ----------
IAQ_LEVELS = [
    (50, "Відмінне", "#5bffad"),
    (100, "Добре", "#9be564"),
    (150, "Легке забруднення", "#f1c40f"),
    (200, "Помірне забруднення", "#e67e22"),
    (250, "Сильне забруднення", "#ff5c5c"),
    (350, "Дуже сильне забруднення", "#c04bff"),
]


def iaq_level(value):
    for limit, label, color in IAQ_LEVELS:
        if value <= limit:
            return label, color
    return "Екстремальне забруднення", "#ff2d55"


def dew_point(temp_c, humidity):
    """Точка роси (формула Магнуса), °C."""
    if temp_c is None or humidity is None or humidity <= 0:
        return None
    a, b = 17.62, 243.12
    g = math.log(humidity / 100) + a * temp_c / (b + temp_c)
    return b * g / (a - g)


def dew_comfort(dp):
    if dp < 10:
        return "Сухо"
    if dp < 16:
        return "Комфортно"
    if dp < 18:
        return "Трохи волого"
    if dp < 21:
        return "Волого, відчувається задуха"
    return "Дуже волого"


def abs_humidity(temp_c, humidity):
    """Абсолютна вологість повітря, г/м³."""
    if temp_c is None or humidity is None or humidity <= 0:
        return None
    svp = 6.112 * math.exp((17.67 * temp_c) / (temp_c + 243.5))
    return (svp * humidity * 2.1674) / (273.15 + temp_c)


def apparent_temp(temp_c, humidity):
    """Відчувана температура (формула Стедмана для приміщення/штилю), °C."""
    if temp_c is None or humidity is None:
        return None
    e = (humidity / 100.0) * 6.105 * math.exp((17.27 * temp_c) / (237.7 + temp_c))
    return temp_c + 0.33 * e - 4.00


def apparent_comfort(at):
    if at < 16:
        return "Прохолодно"
    if at < 24:
        return "Комфортно"
    if at < 27:
        return "Тепло"
    if at < 32:
        return "Спекотно / задушливо"
    return "Сильна спека"


def comfort_index_card(dp_row, iaq):
    """Зведений індекс комфорту мікроклімату (температура, вологість, IAQ)."""
    if dp_row is None and iaq is None:
        return card("🏠 Індекс комфорту", "Немає даних")
    score = 100
    notes = []
    t = dp_row.get("temperature") if dp_row else None
    h = dp_row.get("humidity") if dp_row else None
    if isinstance(t, (int, float)):
        if t < 18:
            score -= 20
            notes.append("прохолодно")
        elif t < 19.5:
            score -= 8
            notes.append("свіжо")
        elif t > 27:
            score -= 25
            notes.append("спекотно")
        elif t > 24.5:
            score -= 10
            notes.append("тепло")
    if isinstance(h, (int, float)):
        if h < 30:
            score -= 20
            notes.append("дуже сухо")
        elif h < 40:
            score -= 10
            notes.append("сухувато")
        elif h > 70:
            score -= 20
            notes.append("висока вологість")
        elif h > 60:
            score -= 10
            notes.append("вологість трохи підвищена")
    if isinstance(iaq, (int, float)):
        iaq_i = int(round(iaq))
        if iaq > 200:
            score -= 40
            notes.insert(0, f"потрібно провітрити (IAQ {iaq_i})")
        elif iaq > 150:
            score -= 25
            notes.insert(0, f"провітріть кімнату (IAQ {iaq_i})")
        elif iaq > 100:
            score -= 10
            notes.append(f"повітря помірне (IAQ {iaq_i})")
    score = max(0, min(100, score))
    if isinstance(iaq, (int, float)) and iaq > 200:
        val, col = "Погане повітря", RED
    elif isinstance(iaq, (int, float)) and iaq > 150:
        val, col = "Потрібно провітрити", YELLOW
    elif score >= 85:
        val, col = "Ідеально", GREEN
    elif score >= 65:
        val, col = "Комфортно", GREEN
    elif score >= 45:
        val, col = "Задовільно", YELLOW
    else:
        val, col = "Некомфортно", RED
    sub = (
        f"Оцінка: {score}/100\nПорада: " + " · ".join(notes)
        if notes else f"Оцінка: {score}/100\nОптимальний мікроклімат у приміщенні"
    )
    return card("🏠 Індекс комфорту", val, sub=sub, pct=score, color=col, bar_color=col)


def radiation_week_card(rows):
    """Статистика радіації за 7 днів, добова доза та запас до порогу 0.30."""
    since = time.time() - 604800
    r7 = [r["usvh"] for r in rows if r.get("time", 0) >= since and isinstance(r.get("usvh"), (int, float))]
    if not r7:
        return card("📅 Статистика за 7 днів", "Збір даних…")
    min7, max7, avg7 = min(r7), max(r7), sum(r7) / len(r7)
    daily_usv = avg7 * 24.0
    cur = radiation.get("usvh")
    ref = cur if isinstance(cur, (int, float)) else avg7
    margin_pct = max(0, int(round((1.0 - ref / 0.30) * 100)))
    col = GREEN if avg7 <= 0.20 else YELLOW if avg7 < 0.30 else RED
    w_label = "Безпечно" if avg7 <= 0.20 else "Підвищено" if avg7 < 0.30 else "Небезпечно"
    return card(
        "📅 Статистика за 7 днів",
        f"~{daily_usv:.2f} мкЗв/добу · {w_label}",
        sub=f"Мін {min7:.3f} · Сер {avg7:.3f} · Макс {max7:.3f} мкЗв/год\nНорма до 7.2 мкЗв/добу · Запас до 0.30: {margin_pct}%",
        color=col
    )


def radiation_analytics(rows):
    """Середнє за 24 год і 7 дн, пік за 24 год (з часом) та еквівалентна річна доза."""
    now = time.time()
    r24 = [r for r in rows if r.get("time", 0) >= now - 86400 and isinstance(r.get("usvh"), (int, float))]
    r7d = [r for r in rows if r.get("time", 0) >= now - 604800 and isinstance(r.get("usvh"), (int, float))]
    if not r24 and not r7d:
        return None
    avg24 = sum(r["usvh"] for r in r24) / len(r24) if r24 else None
    avg7d = sum(r["usvh"] for r in r7d) / len(r7d) if r7d else None
    peak_val, peak_time = None, None
    if r24:
        pk = max(r24, key=lambda r: r["usvh"])
        peak_val = pk["usvh"]
        peak_time = time.strftime("%H:%M", time.localtime(pk["time"]))
    base = avg24 if avg24 is not None else avg7d
    annual_msv = (base * 8760.0 / 1000.0) if base is not None else None
    return {
        "avg24": avg24, "avg7d": avg7d,
        "peak_val": peak_val, "peak_time": peak_time,
        "annual_msv": annual_msv,
    }


def battery_eta_text(rows):
    """Оцінка залишку заряду батареї дозиметра за темпом розряду в історії."""
    now = time.time()
    pts = [
        r for r in rows
        if r.get("time", 0) >= now - 12 * 3600 and isinstance(r.get("bat"), (int, float))
    ]
    if len(pts) < 2:
        return None
    cur = pts[-1]
    older = [r for r in pts[:-1] if cur["time"] - r["time"] >= 1800]
    if not older:
        return None
    ref = older[0]
    dt_h = (cur["time"] - ref["time"]) / 3600.0
    if dt_h <= 0:
        return None
    diff = cur["bat"] - ref["bat"]
    if diff >= 2:
        return "⚡ Заряджається"
    if diff <= -2 and cur["bat"] > 0:
        rate = (-diff) / dt_h
        if rate > 0.05:
            eta_h = cur["bat"] / rate
            if eta_h > 48:
                return f"Орієнтовно залишилось ~{eta_h / 24:.1f} дн"
            return f"Орієнтовно залишилось ~{eta_h:.0f} год"
    return None


def last_value(rows, key):
    for row in reversed(rows):
        value = row.get(key)
        if isinstance(value, (int, float)):
            return value
    return None


def barometer_forecast(pressure, rate):
    """Короткий прогноз погоди на 6–12 год за тиском (hPa) та швидкістю зміни за 3 год."""
    if pressure >= 1022:
        if rate >= 1.0:
            return "☀️ Ясно, стійка суха погода"
        if rate <= -3.5:
            return "💨 Вітряно, можлива зміна погоди"
        if rate <= -1.0:
            return "🌤️ Переважно ясно, можлива хмарність"
        return "☀️ Стійка ясна погода"
    if pressure >= 1008:
        if rate >= 3.5:
            return "🌤️ Швидке прояснення, можливий вітер"
        if rate >= 1.0:
            return "🌤️ Покращення, переважно без опадів"
        if rate <= -3.5:
            return "⛈️ Різке погіршення: дощ, вітер або шторм"
        if rate <= -1.0:
            return "🌦️ Хмарно, ймовірні опади"
        return "⛅ Мінлива хмарність, без різких змін"
    if rate >= 3.5:
        return "🌦️ Поступове покращення, але вітряно"
    if rate >= 1.0:
        return "⛅ Прояснення, тиск вирівнюється"
    if rate <= -3.5:
        return "⛈️ Штормова погода, сильні опади й вітер"
    if rate <= -1.0:
        return "🌧️ Дощ / негода посилюється"
    return "🌧️ Похмуро, можливі опади"


def pressure_trend(rows):
    """Тенденція тиску приблизно за 3 години (береться найближча точка в межах 1-4 годин тому)."""
    points = [r for r in rows if isinstance(r.get("pressure"), (int, float))]
    if not points:
        return None
    last = points[-1]
    target = last["time"] - 3 * 3600
    candidates = [
        r for r in points
        if last["time"] - 4 * 3600 <= r["time"] <= last["time"] - 3600
    ]
    if not candidates:
        return None
    old = min(candidates, key=lambda r: abs(r["time"] - target))
    hours = (last["time"] - old["time"]) / 3600
    delta = last["pressure"] - old["pressure"]
    rate = delta * 3 / hours  # для оцінки приводимо до швидкості за 3 години
    if abs(rate) < 1:
        arrow, text, hint, color = "→", "Стабільний", "Без суттєвих змін погоди", GREEN
    elif rate > 0:
        if rate >= 3.5:
            arrow, text, hint, color = "↑", "Швидко росте", "Різке зростання, можливий вітер", YELLOW
        else:
            arrow, text, hint, color = "↗", "Повільно росте", "Ймовірне покращення погоди", GREEN
    else:
        if rate <= -3.5:
            arrow, text, hint, color = "↓", "Швидко падає", "Різке падіння, можливі опади чи шторм", RED
        else:
            arrow, text, hint, color = "↘", "Повільно падає", "Можливе погіршення погоди", YELLOW
    forecast = barometer_forecast(last["pressure"], rate)
    return {
        "arrow": arrow, "text": text, "hint": hint, "color": color,
        "delta": delta, "hours": round(hours, 1), "forecast": forecast
    }


def barometer_card(rows):
    title = "Барометр · тенденція"
    points = [r for r in rows if isinstance(r.get("pressure"), (int, float))]
    if not points:
        return card(title, "Немає даних", icon="barometer")
    trend = pressure_trend(rows)
    if trend is None:
        span = (points[-1]["time"] - points[0]["time"]) / 3600
        if span < 1:
            return card(title, "Збір даних…", sub=f"Потрібна історія від 1 години, зараз {span:.1f} год", icon="barometer")
        return card(title, "Збір даних…", sub="Немає вимірювань за 1-4 години до останнього (була перерва в даних)", icon="barometer")
    return card(
        title, f"{trend['arrow']} {trend['text']}",
        sub=f"{trend['delta']:+.1f} hPa за {trend['hours']:g} год\nПрогноз (6–12 год): {trend['forecast']}",
        color=trend["color"], icon="barometer"
    )


def day_range(rows, key, unit, digits=2):
    since = time.time() - 86400
    values = [
        r[key] for r in rows
        if r.get("time", 0) >= since and isinstance(r.get(key), (int, float))
    ]
    if not values:
        return None
    return f"Мін {min(values):.{digits}f} · Макс {max(values):.{digits}f} {unit} за 24 год"


def bucketize(rows, since, keys, max_points=400, digits=2, candle_buckets=36):
    """Відбирає рядки за період, усереднює їх до ~max_points точок для лінії та формує свічки OHLC."""
    rows = [r for r in rows if r.get("time", 0) >= since]
    step = max(1, -(-len(rows) // max_points))
    out = {"t": [], "candles": {}, "min": {}, "max": {}}
    for key in keys:
        out[key] = []
        out["min"][key] = []
        out["max"][key] = []
    for i in range(0, len(rows), step):
        chunk = rows[i:i + step]
        out["t"].append(int(chunk[-1]["time"]))
        for key in keys:
            values = [r[key] for r in chunk if isinstance(r.get(key), (int, float))]
            out[key].append(round(sum(values) / len(values), digits) if values else None)

    # Коридор мін–макс: ковзне вікно ~1/30 періоду навколо кожної точки,
    # щоб смуга показувала реальний розкид, а не лише кілька сусідніх вимірів.
    if rows:
        times = [r.get("time", 0) for r in rows]
        half = max(300, (times[-1] - times[0]) / 60)
        for key in keys:
            vals = [(r.get(key) if isinstance(r.get(key), (int, float)) else None) for r in rows]
            for t in out["t"]:
                lo = bisect.bisect_left(times, t - half)
                hi = bisect.bisect_right(times, t + half)
                window = [v for v in vals[lo:hi] if v is not None]
                out["min"][key].append(round(min(window), digits) if window else None)
                out["max"][key].append(round(max(window), digits) if window else None)

    c_step = max(1, -(-len(rows) // candle_buckets))
    c_times = []
    for key in keys:
        out["candles"][key] = []
    prev_close = {}
    for i in range(0, len(rows), c_step):
        chunk = rows[i:i + c_step]
        c_times.append(int(chunk[-1]["time"]))
        for key in keys:
            vals = [r[key] for r in chunk if isinstance(r.get(key), (int, float))]
            if vals:
                o_val = prev_close.get(key, vals[0])
                c_val = vals[-1]
                h_val = max(vals + [o_val])
                l_val = min(vals + [o_val])
                prev_close[key] = c_val
                out["candles"][key].append({
                    "o": round(o_val, digits),
                    "h": round(h_val, digits),
                    "l": round(l_val, digits),
                    "c": round(c_val, digits)
                })
            else:
                out["candles"][key].append(None)
    out["candles"]["t"] = c_times
    return out


# ---------- кольори та картки ----------
GREEN, YELLOW, RED = "#5bffad", "#f1c40f", "#ff5c5c"


def clamp_pct(value):
    return max(0.0, min(100.0, float(value)))


def usage_color(pct):
    return GREEN if pct < 60 else YELLOW if pct < 85 else RED


def quality_color(pct):
    return GREEN if pct >= 60 else YELLOW if pct >= 35 else RED


def card(label, value, sub=None, pct=None, color=None, bar_color=None, icon=None):
    """Картка для сторінки. pct (0-100) малює смужку під значенням."""
    bar = None
    if pct is not None:
        bar = {"pct": round(clamp_pct(pct), 1), "color": bar_color or color or GREEN}
    out = {"label": label, "value": value, "sub": sub, "bar": bar, "color": color}
    if icon:
        out["icon"] = icon
    return out


def rssi_quality(rssi):
    if rssi >= -70:
        return "Відмінний"
    if rssi >= -90:
        return "Добрий"
    if rssi >= -105:
        return "Помірний"
    return "Слабкий"


def snr_quality(snr):
    if snr >= 5:
        return "Відмінний"
    if snr >= 0:
        return "Добрий"
    if snr >= -7:
        return "Помірний"
    return "Слабкий"


def wifi_quality(dbm):
    if dbm >= -55:
        return "Відмінний"
    if dbm >= -67:
        return "Добрий"
    if dbm >= -75:
        return "Помірний"
    return "Слабкий"


def rad_level(usvh):
    if usvh is None:
        return "Очікування даних", None
    if usvh >= 0.30:
        return "🚨 ТРИВОГА! Вище 0.30 мкЗв/год", RED
    if usvh > 0.20:
        return "Підвищений фон", YELLOW
    return "Нормальний фон", GREEN


MQTT_HOST = "127.0.0.1"
MQTT_PORT = 1883
MQTT_USER = "example_mqtt_user"

TELEMETRY_FILE = "/home/example/mesh-monitor/telemetry.json"
HISTORY_FILE = "/home/example/mesh-monitor/history.json"
WEATHER_HISTORY_FILE = "/home/example/mesh-monitor/weather_history.json"
SYS_HISTORY_FILE = "/home/example/mesh-monitor/sys_history.json"
RAD_FILE = "/home/example/mesh-monitor/radiation.json"
RAD_HISTORY_FILE = "/home/example/mesh-monitor/radiation_history.json"
EVENTS_FILE = "/home/example/mesh-monitor/events.json"
EVENTS_MAX = 40
RAD_OFFLINE_SEC = 35 * 60     # тиша дозиметра > 35 хв
WEATHER_OFFLINE_SEC = 60 * 60 # тиша метеостанції > 60 хв
SYS_SAMPLE_SECONDS = 60       # как часто писать точку для графиков CPU/сети
SYS_SAVE_SECONDS = 1800       # как часто сохранять историю на microSD
SYS_HISTORY_MAX = 10080       # 7 суток по минуте
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
TINYGS_HOST = os.environ.get("TINYGS_HOST", "").strip()
TINYGS_USER = os.environ.get("TINYGS_USER", "admin").strip()
TINYGS_PASS = os.environ.get("TINYGS_PASS", "").strip()
TINYGS_STATION_URL = os.environ.get("TINYGS_STATION_URL", "").strip()
TINYGS_TG_NOTIFY = os.environ.get("TINYGS_TG_NOTIFY", "1").strip().lower() not in ("0", "false", "no", "off")
TINYGS_TG_BOT_TOKEN = os.environ.get("TINYGS_TG_BOT_TOKEN", "").strip()
TINYGS_SUMMARY_HOUR = int(os.environ.get("TINYGS_SUMMARY_HOUR", "20") or 20)
TINYGS_STATE_FILE = "/home/example/mesh-monitor/tinygs_state.json"
TINYGS_PACKETS_FILE = "/home/example/mesh-monitor/tinygs_packets.json"
TINYGS_DAILY_FILE = "/home/example/mesh-monitor/tinygs_daily.json"
telemetry = {
    "temperature": "Нет данных",
    "humidity": "Нет данных",
    "pressure": "Нет данных",
    "iaq": "Нет данных",
    "updated": "Ожидание телеметрии"
}

try:
    with open(TELEMETRY_FILE, "r") as f:
        saved_telemetry = json.load(f)
    telemetry.update(saved_telemetry)
    for _k in ("temperature", "humidity", "pressure"):
        telemetry[_k] = round_text(telemetry[_k])
except (OSError, ValueError):
    pass

radiation = {
    "usvh": None,
    "avg3h": None,
    "cpm": None,
    "battery": None,
    "voltage": None,
    "rssi": None,
    "alarm": False,
    "updated": "Очікування даних"
}
try:
    with open(RAD_FILE, "r") as f:
        saved_rad = json.load(f)
    if isinstance(saved_rad, dict):
        radiation.update(saved_rad)
except (OSError, ValueError):
    pass

last_seen = 0
nodes = {}
net_speed = {"iface": None, "rx": None, "tx": None}
ygg_speed = {"rx": None, "tx": None, "rx_total": None, "tx_total": None}
sys_state = {"cpu_usage": None, "cpu_temp": None, "wifi": None}
sys_history = []
history = []
weather_history = []
rad_history = []
events = []
_events_lock = threading.Lock()
_alert_state = {
    "storm": False,
    "cpu_hot": False,
    "uv": False,
    "rad_alarm": False,
    "rad_offline": False,
    "weather_offline": False,
    "tinygs_offline": False,
    "svc": {},
    "last_ban_tg": 0.0,
}

tinygs_state = {"packets_total": 0, "packets_today": 0, "today": "", "last_sig": "", "last_pkt": None, "send_crc_err": True}
tinygs_packets = []
tinygs_daily = {}
try:
    with open(TINYGS_STATE_FILE, "r") as f:
        saved_tgs = json.load(f)
    if isinstance(saved_tgs, dict):
        tinygs_state.update(saved_tgs)
except (OSError, ValueError):
    pass

_tinygs_lock = threading.Lock()
_tinygs_cache = {"time": 0.0, "data": None, "fails": 0}


def _record_tinygs_daily(pkt):
    """Оновлює денний агрегат tinygs_daily (викликається під _tinygs_lock)."""
    ts = pkt.get("time")
    if not isinstance(ts, (int, float)):
        return
    day_key = time.strftime("%Y-%m-%d", time.localtime(ts))
    rec = tinygs_daily.setdefault(day_key, {"total": 0, "ok": 0, "crc": 0, "sats": {}, "best": None})
    rec["total"] = int(rec.get("total") or 0) + 1
    if pkt.get("crc_ok"):
        rec["ok"] = int(rec.get("ok") or 0) + 1
    else:
        rec["crc"] = int(rec.get("crc") or 0) + 1
    sat = pkt.get("sat") or "—"
    sats = rec.setdefault("sats", {})
    sats[sat] = int(sats.get(sat) or 0) + 1
    snr = pkt.get("snr")
    if isinstance(snr, (int, float)):
        best = rec.get("best")
        if not isinstance(best, dict) or not isinstance(best.get("snr"), (int, float)) or snr > best["snr"]:
            rec["best"] = {
                "sat": sat,
                "snr": snr,
                "rssi": pkt.get("rssi"),
                "freq": pkt.get("freq"),
                "crc_ok": bool(pkt.get("crc_ok")),
            }


def _strip_tags(text):
    return re.sub(r"<[^>]*>", "", str(text or "")).strip()


def _parse_el_deg(az_el_str):
    m = re.search(r"/\s*(-?\d+(?:\.\d+)?)", str(az_el_str or ""))
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def get_tinygs(force=False):
    """Живі дані зі станції TinyGS у локальній мережі (http://<TINYGS_HOST>/wm, кеш 20 с)."""
    if not TINYGS_HOST:
        return None
    now = time.time()
    with _tinygs_lock:
        if not force and _tinygs_cache["data"] is not None and (now - _tinygs_cache["time"]) < 20:
            return dict(_tinygs_cache["data"])

    url = f"http://{TINYGS_HOST}/wm"
    req = urllib.request.Request(url, headers={"User-Agent": "MeshMonitor/1.0"})
    if TINYGS_PASS:
        token = base64.b64encode(f"{TINYGS_USER}:{TINYGS_PASS}".encode("utf-8")).decode("ascii")
        req.add_header("Authorization", f"Basic {token}")

    try:
        with urllib.request.urlopen(req, timeout=2.5) as resp:
            raw = resp.read().decode("utf-8", "replace").strip()
        parts = [_strip_tags(x) for x in raw.split(",")]
        if len(parts) < 24:
            raise ValueError(f"TinyGS /wm fields={len(parts)}")

        def _f(idx):
            try:
                return float(parts[idx])
            except (IndexError, ValueError):
                return None

        mod = parts[2] or "LoRa"
        freq = parts[3] or "433"
        offset = parts[4]
        p1 = parts[5]
        p2 = parts[6]
        bw = parts[7]
        station = parts[8] or "TinyGS"
        fw = parts[9]
        mqtt_st = parts[10] or "—"
        wifi_rssi = _f(11)
        radio_st = parts[12] or "—"
        noise_dbm = _f(13)
        sat = parts[14] or "—"
        lat_lon = parts[15]
        az_el = parts[16]
        el_deg = _parse_el_deg(az_el)
        doppler = parts[17]
        pkt_time = parts[20]
        pkt_rssi = parts[21]
        pkt_snr = parts[22]
        pkt_ferr = parts[23]
        pkt_note = parts[24] if len(parts) > 24 else ""

        today_str = time.strftime("%Y-%m-%d", time.localtime(now))
        new_pkt_msg = None
        new_pkt_tg = None
        new_pkt_silent = False
        new_pkt_level = "ok"
        with _tinygs_lock:
            if tinygs_state.get("today") != today_str:
                tinygs_state["today"] = today_str
                tinygs_state["packets_today"] = 0
            if pkt_time and pkt_time.lower() != "waiting":
                sig = f"{pkt_time}|{pkt_rssi}|{pkt_snr}|{pkt_ferr}"
                if sig != tinygs_state.get("last_sig"):
                    tinygs_state["last_sig"] = sig
                    tinygs_state["packets_total"] = int(tinygs_state.get("packets_total") or 0) + 1
                    tinygs_state["packets_today"] = int(tinygs_state.get("packets_today") or 0) + 1
                    tinygs_state["last_pkt"] = {
                        "sat": sat,
                        "freq": freq,
                        "mod": mod,
                        "time": pkt_time,
                        "date": time.strftime("%d.%m", time.localtime(now)),
                        "ts": int(now),
                        "rssi": pkt_rssi,
                        "snr": pkt_snr,
                        "ferr": pkt_ferr,
                        "note": pkt_note,
                    }
                    save_json(TINYGS_STATE_FILE, tinygs_state)
                    has_crc = "crc" in pkt_note.lower()
                    pkt_rec = {
                        "time": int(now),
                        "sat": sat,
                        "freq": freq,
                        "mod": mod,
                        "rssi": _f(21),
                        "snr": _f(22),
                        "ferr": pkt_ferr,
                        "crc_ok": not has_crc,
                    }
                    tinygs_packets.append(pkt_rec)
                    tinygs_packets[:] = tinygs_packets[-2500:]
                    save_json(TINYGS_PACKETS_FILE, tinygs_packets)
                    _record_tinygs_daily(pkt_rec)
                    save_json(TINYGS_DAILY_FILE, tinygs_daily)
                    crc_tag = " (CRC error)" if has_crc else ""
                    new_pkt_level = "warn" if has_crc else "ok"
                    new_pkt_silent = has_crc
                    new_pkt_msg = (
                        f"🛰️ TinyGS: пакет від {sat} ({freq} МГц · RSSI {pkt_rssi} · SNR {pkt_snr}){crc_tag}"
                    )
                    if mod.lower() == "lora":
                        mod_desc = f"{mod} SF{p1} · CR{p2} · BW {bw} кГц"
                    else:
                        mod_desc = f"{mod} · BW {bw} кГц"
                    st_line = "⚠️ CRC error" if has_crc else "✅ CRC OK"
                    noise_line = f"{noise_dbm:.1f} dBm" if isinstance(noise_dbm, (int, float)) else "—"
                    p_day_n = tinygs_state["packets_today"]
                    p_tot_n = tinygs_state["packets_total"]
                    new_pkt_tg = (
                        f"🛰️ TinyGS · Пакет #{p_day_n} за добу (всього {p_tot_n})\n"
                        f"Супутник: {sat}\n"
                        f"Частота: {freq} МГц ({mod_desc})\n"
                        f"Сигнал: RSSI {pkt_rssi} dBm · SNR {pkt_snr} дБ\n"
                        f"Δf: {pkt_ferr} Гц · Шум ефіру: {noise_line}\n"
                        f"Статус: {st_line}"
                    )
                    if TINYGS_STATION_URL:
                        new_pkt_tg += f"\n🔗 {TINYGS_STATION_URL}"

            data_out = {
                "online": True,
                "station": station,
                "fw": fw,
                "mqtt": mqtt_st,
                "wifi_rssi": wifi_rssi,
                "radio": radio_st,
                "noise": noise_dbm,
                "mod": mod,
                "freq": freq,
                "offset": offset,
                "p1": p1,
                "p2": p2,
                "bw": bw,
                "sat": sat,
                "lat_lon": lat_lon,
                "az_el": az_el,
                "el_deg": el_deg,
                "doppler": doppler,
                "packets_total": int(tinygs_state.get("packets_total") or 0),
                "packets_today": int(tinygs_state.get("packets_today") or 0),
                "last_pkt": dict(tinygs_state["last_pkt"]) if isinstance(tinygs_state.get("last_pkt"), dict) else None,
            }
            _tinygs_cache["time"] = now
            _tinygs_cache["data"] = data_out
            _tinygs_cache["fails"] = 0
            send_crc = bool(tinygs_state.get("send_crc_err", True))

        tgs_bot = TINYGS_TG_BOT_TOKEN or None
        if _alert_state.get("tinygs_offline"):
            _alert_state["tinygs_offline"] = False
            log_event(
                f"✅ Станція TinyGS ({station}) знову на зв'язку",
                level="ok", tg=bool(TINYGS_TG_BOT_TOKEN and TINYGS_TG_NOTIFY), tg_token=tgs_bot
            )
        if new_pkt_msg:
            should_tg = bool(TINYGS_TG_NOTIFY and (not new_pkt_silent or send_crc))
            log_event(
                new_pkt_msg,
                level=new_pkt_level,
                tg=should_tg,
                tg_text=new_pkt_tg,
                tg_token=tgs_bot,
                tg_silent=new_pkt_silent,
            )
        return dict(data_out)
    except Exception:
        with _tinygs_lock:
            _tinygs_cache["fails"] = _tinygs_cache.get("fails", 0) + 1
            fails = _tinygs_cache["fails"]
            data_out = {
                "online": False,
                "packets_total": int(tinygs_state.get("packets_total") or 0),
                "packets_today": int(tinygs_state.get("packets_today") or 0),
                "last_pkt": dict(tinygs_state["last_pkt"]) if isinstance(tinygs_state.get("last_pkt"), dict) else None,
            }
            _tinygs_cache["time"] = now
            _tinygs_cache["data"] = data_out
        if fails >= 3 and not _alert_state.get("tinygs_offline"):
            _alert_state["tinygs_offline"] = True
            log_event(
                f"⚠️ Станція TinyGS ({TINYGS_HOST}) не відповідає",
                level="warn", tg=bool(TINYGS_TG_BOT_TOKEN and TINYGS_TG_NOTIFY),
                tg_token=(TINYGS_TG_BOT_TOKEN or None)
            )
        return dict(data_out)

for filename, target in [
    (HISTORY_FILE, history),
    (WEATHER_HISTORY_FILE, weather_history),
    (SYS_HISTORY_FILE, sys_history),
    (RAD_HISTORY_FILE, rad_history),
    (EVENTS_FILE, events),
    (TINYGS_PACKETS_FILE, tinygs_packets),
]:
    try:
        with open(filename, "r") as f:
            saved = json.load(f)
        if isinstance(saved, list):
            target.extend(saved)
    except (OSError, ValueError):
        pass

if not tinygs_packets and events:
    _tgs_re = re.compile(r"TinyGS: пакет від (.+?) \(([\d.]+) МГц · RSSI (-?[\d.]+) · SNR (-?[\d.]+)\)(.*)")
    for _ev in events:
        _ts = _ev.get("ts")
        if not isinstance(_ts, (int, float)):
            continue
        _m = _tgs_re.search(_ev.get("text", ""))
        if _m:
            tinygs_packets.append({
                "time": int(_ts),
                "sat": _m.group(1),
                "freq": _m.group(2),
                "mod": "LoRa",
                "rssi": float(_m.group(3)),
                "snr": float(_m.group(4)),
                "ferr": None,
                "crc_ok": "crc" not in _m.group(5).lower(),
            })
    if tinygs_packets:
        tinygs_packets.sort(key=lambda p: p.get("time", 0))
        tinygs_packets[:] = tinygs_packets[-2500:]
        save_json(TINYGS_PACKETS_FILE, tinygs_packets)

try:
    with open(TINYGS_DAILY_FILE, "r") as f:
        _saved_daily = json.load(f)
    if isinstance(_saved_daily, dict):
        tinygs_daily.update(_saved_daily)
except (OSError, ValueError):
    pass

if not tinygs_daily and tinygs_packets:
    for _p in tinygs_packets:
        _record_tinygs_daily(_p)
    if tinygs_daily:
        save_json(TINYGS_DAILY_FILE, tinygs_daily)

if weather_history:
    last_seen = weather_history[-1].get("time", 0) or 0
if rad_history and not radiation.get("ts"):
    radiation["ts"] = rad_history[-1].get("time", 0) or 0


def send_telegram(text, token=None, chat_id=None, silent=False):
    """Асинхронне надсилання сповіщення в Telegram (не блокує Flask/MQTT)."""
    tok = (token or TG_BOT_TOKEN or "").strip()
    cid = (chat_id or TG_CHAT_ID or "").strip()
    if not tok or not cid:
        return
    def _send():
        try:
            url = f"https://api.telegram.org/bot{tok}/sendMessage"
            payload = {
                "chat_id": cid,
                "text": text,
                "disable_web_page_preview": "true",
            }
            if silent:
                payload["disable_notification"] = "true"
            data = urllib.parse.urlencode(payload).encode("utf-8")
            req = urllib.request.Request(url, data=data, method="POST")
            with urllib.request.urlopen(req, timeout=10) as resp:
                resp.read()
        except Exception as e:
            print(f"Telegram send error: {e}", flush=True)
    threading.Thread(target=_send, daemon=True).start()


def log_event(text, level="info", tg=False, tg_text=None, tg_token=None, tg_silent=False):
    """Запис події в журнал (до 40 подій у events.json) та опціонально в Telegram."""
    entry = {
        "ts": int(time.time()),
        "time": time.strftime("%d.%m %H:%M"),
        "level": level,
        "text": text,
    }
    with _events_lock:
        events.append(entry)
        events[:] = events[-EVENTS_MAX:]
        snapshot = list(events)
    save_json(EVENTS_FILE, snapshot)
    if tg:
        send_telegram(tg_text or f"📡 Mesh Monitor\n{text}", token=tg_token, silent=tg_silent)


def sensor_silence_info():
    """Повертає (rad_age_min, rad_offline, weather_age_min, weather_offline)."""
    now = time.time()
    rad_ts = radiation.get("ts") or (rad_history[-1].get("time", 0) if rad_history else 0)
    w_ts = last_seen or (weather_history[-1].get("time", 0) if weather_history else 0)
    rad_age = int((now - rad_ts) // 60) if rad_ts > 0 else None
    w_age = int((now - w_ts) // 60) if w_ts > 0 else None
    rad_off = bool(rad_ts > 0 and (now - rad_ts) >= RAD_OFFLINE_SEC)
    w_off = bool(w_ts > 0 and (now - w_ts) >= WEATHER_OFFLINE_SEC)
    return rad_age, rad_off, w_age, w_off


_UA_MONTHS = (
    "", "січень", "лютий", "березень", "квітень", "травень", "червень",
    "липень", "серпень", "вересень", "жовтень", "листопад", "грудень",
)


def _format_ok_line(label, total, ok, crc):
    if total > 0:
        pct = (ok / total) * 100.0
        return f"{label}: {total} (✅ CRC OK: {ok} — {pct:.1f}% · ⚠️ CRC err: {crc})"
    return f"{label}: 0 (успішних: —)"


def _aggregate_tinygs_daily(prefixes):
    """Повертає (total, ok, crc, active_days, sats_dict, best_pkt) з tinygs_daily для заданих префіксів дат."""
    total = ok = crc = active_days = 0
    sats = {}
    best = None
    with _tinygs_lock:
        items = [
            (k, v) for k, v in tinygs_daily.items()
            if isinstance(v, dict) and any(k.startswith(pref) for pref in prefixes)
        ]
    for _, d in items:
        dt = int(d.get("total") or 0)
        if dt > 0:
            active_days += 1
        total += dt
        ok += int(d.get("ok") or 0)
        crc += int(d.get("crc") or 0)
        for s, cnt in (d.get("sats") or {}).items():
            sats[s] = sats.get(s, 0) + int(cnt or 0)
        db = d.get("best")
        if isinstance(db, dict) and isinstance(db.get("snr"), (int, float)):
            if not best or db["snr"] > best["snr"]:
                best = dict(db)
    return total, ok, crc, active_days, sats, best


def _build_period_report(title, total, ok, crc, active_days, sats, best):
    lines = [
        f"🛰️ {title}",
        _format_ok_line("Пакети", total, ok, crc),
        f"Активних днів із прийомом: {active_days}",
    ]
    if best:
        b_ok = "CRC OK" if best.get("crc_ok") else "CRC err"
        lines.append(
            f"Найкращий сигнал: {best.get('sat', '—')} (SNR {best['snr']:.2f} дБ · RSSI {best.get('rssi', '—')} dBm · {b_ok})"
        )
    if sats:
        top_sats = ", ".join(f"{k} ({v})" for k, v in sorted(sats.items(), key=lambda x: -x[1])[:8])
        lines.append(f"Топ супутників: {top_sats}")
    if TINYGS_STATION_URL:
        lines.append(f"🔗 {TINYGS_STATION_URL}")
    return "\n".join(lines)


def check_tinygs_summaries():
    """Регулярні звіти TinyGS: добовий (20:00), місячний (1-ше о 05:00), річний (1 січня о 05:30) і квартальний (о 06:00)."""
    if not TINYGS_HOST or not TINYGS_TG_NOTIFY:
        return
    now = time.time()
    lt = time.localtime(now)
    tgs_bot = TINYGS_TG_BOT_TOKEN or None

    # 1. Добовий звіт (щодня о TINYGS_SUMMARY_HOUR, за замовчуванням 20:00)
    if lt.tm_hour == TINYGS_SUMMARY_HOUR:
        today_str = time.strftime("%Y-%m-%d", lt)
        since_24 = now - 86400
        send_daily = False
        with _tinygs_lock:
            if tinygs_state.get("last_summary_date") != today_str:
                tinygs_state["last_summary_date"] = today_str
                save_json(TINYGS_STATE_FILE, tinygs_state)
                pkts_24 = [p for p in tinygs_packets if isinstance(p.get("time"), (int, float)) and p["time"] >= since_24]
                tot_all = int(tinygs_state.get("packets_total") or 0)
                send_daily = True

        if send_daily:
            total_24 = len(pkts_24)
            ok_24 = sum(1 for p in pkts_24 if p.get("crc_ok"))
            crc_24 = total_24 - ok_24
            noise_vals = [
                r["tinygs_noise"] for r in list(sys_history)
                if r.get("time", 0) >= since_24 and isinstance(r.get("tinygs_noise"), (int, float))
            ]
            tgs = get_tinygs(force=False)
            st_txt = "Онлайн" if (tgs and tgs.get("online")) else "Офлайн"
            if tgs and tgs.get("online") and isinstance(tgs.get("wifi_rssi"), (int, float)):
                st_txt += f" (Wi-Fi {int(round(tgs['wifi_rssi']))} dBm)"

            lines = [
                f"🛰️ TinyGS · Добовий звіт ({time.strftime('%d.%m', lt)} {lt.tm_hour:02d}:{lt.tm_min:02d})",
                f"Станція: {st_txt}",
                _format_ok_line("Пакети за 24 год", total_24, ok_24, crc_24),
                f"Всього з моменту запуску: {tot_all}",
            ]
            with_snr = [p for p in pkts_24 if isinstance(p.get("snr"), (int, float))]
            if with_snr:
                best = max(with_snr, key=lambda p: p["snr"])
                b_ok = "CRC OK" if best.get("crc_ok") else "CRC err"
                lines.append(
                    f"Найкращий сигнал: {best.get('sat', '—')} (SNR {best['snr']:.2f} дБ · RSSI {best.get('rssi', '—')} dBm · {b_ok})"
                )
            if pkts_24:
                counts = {}
                for p in pkts_24:
                    s = p.get("sat") or "—"
                    counts[s] = counts.get(s, 0) + 1
                top_sats = ", ".join(f"{k} ({v})" for k, v in sorted(counts.items(), key=lambda x: -x[1])[:6])
                lines.append(f"Супутники: {top_sats}")
            if noise_vals:
                avg_n = sum(noise_vals) / len(noise_vals)
                min_n = min(noise_vals)
                lines.append(f"Шум ефіру 24 год: сер. {avg_n:.1f} dBm (найкращ. {min_n:.1f} dBm)")
            if TINYGS_STATION_URL:
                lines.append(f"🔗 {TINYGS_STATION_URL}")

            ok_pct = (ok_24 / total_24 * 100.0) if total_24 else 0.0
            log_event(
                f"🛰️ TinyGS добовий звіт: {total_24} пак. (CRC OK: {ok_24} / {ok_pct:.0f}%)",
                level="info", tg=True, tg_text="\n".join(lines), tg_token=tgs_bot, tg_silent=False
            )

    # 2. Місячний звіт (1-ше число місяця о 05:00 — за минулий місяць)
    if lt.tm_mday == 1 and lt.tm_hour == 5:
        prev_y, prev_m = (lt.tm_year, lt.tm_mon - 1) if lt.tm_mon > 1 else (lt.tm_year - 1, 12)
        m_key = f"{prev_y:04d}-{prev_m:02d}"
        send_m = False
        with _tinygs_lock:
            if tinygs_state.get("last_month_summary") != m_key:
                tinygs_state["last_month_summary"] = m_key
                save_json(TINYGS_STATE_FILE, tinygs_state)
                send_m = True
        if send_m:
            tot, ok, crc, days, sats, best = _aggregate_tinygs_daily([f"{m_key}-"])
            title = f"TinyGS · Місячний звіт ({_UA_MONTHS[prev_m]} {prev_y})"
            msg = _build_period_report(title, tot, ok, crc, days, sats, best)
            pct_str = f"{(ok / tot * 100):.1f}%" if tot else "—"
            log_event(
                f"🛰️ {title}: {tot} пак. (CRC OK: {pct_str})",
                level="info", tg=True, tg_text=msg, tg_token=tgs_bot, tg_silent=False
            )

    # 3. Квартальний звіт (1 січня, 1 квітня, 1 липня, 1 жовтня о 06:00 — за минулий квартал)
    if lt.tm_mday == 1 and lt.tm_mon in (1, 4, 7, 10) and lt.tm_hour == 6:
        q_map = {
            1: (lt.tm_year - 1, 4, (10, 11, 12), "жовтень–грудень"),
            4: (lt.tm_year, 1, (1, 2, 3), "січень–березень"),
            7: (lt.tm_year, 2, (4, 5, 6), "квітень–червень"),
            10: (lt.tm_year, 3, (7, 8, 9), "липень–вересень"),
        }
        q_y, q_num, q_mons, q_span = q_map[lt.tm_mon]
        q_key = f"{q_y:04d}-Q{q_num}"
        send_q = False
        with _tinygs_lock:
            if tinygs_state.get("last_quarter_summary") != q_key:
                tinygs_state["last_quarter_summary"] = q_key
                save_json(TINYGS_STATE_FILE, tinygs_state)
                send_q = True
        if send_q:
            prefs = [f"{q_y:04d}-{m:02d}-" for m in q_mons]
            tot, ok, crc, days, sats, best = _aggregate_tinygs_daily(prefs)
            title = f"TinyGS · Квартальний звіт (Q{q_num} {q_y} · {q_span})"
            msg = _build_period_report(title, tot, ok, crc, days, sats, best)
            pct_str = f"{(ok / tot * 100):.1f}%" if tot else "—"
            log_event(
                f"🛰️ {title}: {tot} пак. (CRC OK: {pct_str})",
                level="info", tg=True, tg_text=msg, tg_token=tgs_bot, tg_silent=False
            )

    # 4. Річний звіт (1 січня о 05:30 — за минулий рік)
    if lt.tm_mon == 1 and lt.tm_mday == 1 and lt.tm_hour == 5 and lt.tm_min >= 30:
        prev_y = lt.tm_year - 1
        y_key = f"{prev_y:04d}"
        send_y = False
        with _tinygs_lock:
            if tinygs_state.get("last_year_summary") != y_key:
                tinygs_state["last_year_summary"] = y_key
                save_json(TINYGS_STATE_FILE, tinygs_state)
                send_y = True
        if send_y:
            tot, ok, crc, days, sats, best = _aggregate_tinygs_daily([f"{y_key}-"])
            title = f"TinyGS · Річний звіт ({prev_y})"
            msg = _build_period_report(title, tot, ok, crc, days, sats, best)
            pct_str = f"{(ok / tot * 100):.1f}%" if tot else "—"
            log_event(
                f"🛰️ {title}: {tot} пак. (CRC OK: {pct_str})",
                level="info", tg=True, tg_text=msg, tg_token=tgs_bot, tg_silent=False
            )


def check_alerts_and_events():
    """Періодична перевірка критичних подій (1 раз на хв у потоці sampler)."""
    # 1. Шторм за барометром (гістерезис -3.5 / -2.0 hPa)
    trend = pressure_trend(list(weather_history))
    if trend and trend.get("delta") is not None:
        d = trend["delta"]
        if d <= -3.5 and not _alert_state["storm"]:
            _alert_state["storm"] = True
            log_event(
                f"⛈️ Штормове падіння тиску ({d:+.1f} hPa за {trend['hours']:g} год)",
                level="err", tg=True,
                tg_text=f"⛈️ Mesh Monitor: Штормове попередження!\nТиск різко падає: {d:+.1f} hPa за {trend['hours']:g} год\n{trend.get('forecast', '')}"
            )
        elif d > -2.0 and _alert_state["storm"]:
            _alert_state["storm"] = False
            log_event("✅ Тиск стабілізувався після штормового падіння", level="ok")

    # 2. Перегрів CPU Pi (гістерезис 75 / 68 °C)
    cpu_t = sys_state.get("cpu_temp")
    if isinstance(cpu_t, (int, float)):
        if cpu_t >= 75.0 and not _alert_state["cpu_hot"]:
            _alert_state["cpu_hot"] = True
            log_event(f"🔥 Перегрів CPU Raspberry Pi: {cpu_t:.1f} °C", level="err", tg=True)
        elif cpu_t < 68.0 and _alert_state["cpu_hot"]:
            _alert_state["cpu_hot"] = False
            log_event(f"✅ Температура CPU повернулась до норми: {cpu_t:.1f} °C", level="ok")

    # 3. Просідання живлення Pi
    pwr = read_power_status()
    if pwr:
        if pwr["active_uv"] and not _alert_state["uv"]:
            _alert_state["uv"] = True
            log_event("⚡ Просідання живлення 5V на Raspberry Pi!", level="err", tg=True)
        elif not pwr["active_uv"] and _alert_state["uv"]:
            _alert_state["uv"] = False
            log_event("✅ Живлення 5V на Raspberry Pi стабілізувалось", level="ok")

    # 4. Радіація в журнал подій (у Telegram шле сам ESP32, щоб не дублювати)
    usvh = radiation.get("usvh")
    if isinstance(usvh, (int, float)):
        if usvh >= 0.30 and not _alert_state["rad_alarm"]:
            _alert_state["rad_alarm"] = True
            log_event(f"🚨 Радіаційна тривога: {usvh:.3f} мкЗв/год", level="err", tg=False)
        elif usvh < 0.25 and _alert_state["rad_alarm"]:
            _alert_state["rad_alarm"] = False
            log_event(f"✅ Радіаційний фон у нормі: {usvh:.3f} мкЗв/год", level="ok", tg=False)

    # 5. Контроль тиші датчиків
    rad_age, rad_off, w_age, w_off = sensor_silence_info()
    if rad_off and not _alert_state["rad_offline"]:
        _alert_state["rad_offline"] = True
        log_event(f"⚠️ Дозиметр ESP32 не відповідає вже {rad_age} хв", level="warn", tg=True)
    elif not rad_off and _alert_state["rad_offline"] and rad_age is not None:
        _alert_state["rad_offline"] = False
        log_event("✅ Зв'язок із дозиметром ESP32 відновлено", level="ok", tg=True)

    if w_off and not _alert_state["weather_offline"]:
        _alert_state["weather_offline"] = True
        log_event(f"⚠️ Метеостанція Heltec V4 не відповідає вже {w_age} хв", level="warn", tg=True)
    elif not w_off and _alert_state["weather_offline"] and w_age is not None:
        _alert_state["weather_offline"] = False
        log_event("✅ Зв'язок із метеостанцією Heltec V4 відновлено", level="ok", tg=True)

    # 6. Системні сервіси (mosquitto, rnsd, yggdrasil)
    for unit, title in (("mosquitto", "Mosquitto MQTT"), ("rnsd", "Reticulum rnsd"), ("yggdrasil", "Yggdrasil")):
        st = service_state(unit)
        prev = _alert_state["svc"].get(unit)
        if prev is None:
            _alert_state["svc"][unit] = st
        elif st != prev:
            _alert_state["svc"][unit] = st
            if st != "active":
                log_event(f"🔴 Сервіс {title} зупинився ({st})", level="err", tg=True)
            else:
                log_event(f"✅ Сервіс {title} знову активний", level="ok", tg=True)

    # 7. Станція TinyGS (нові пакети + добовий, місячний, квартальний і річний звіти)
    get_tinygs(force=False)
    check_tinygs_summaries()

# Последний принятый по радио пакет (RSSI/SNR) храним отдельно и сохраняем на диск,
# чтобы после перезапуска значения не пропадали.
RADIO_FILE = "/home/example/mesh-monitor/radio.json"
radio = {}
try:
    with open(RADIO_FILE, "r") as f:
        saved_radio = json.load(f)
    if isinstance(saved_radio, dict):
        radio.update(saved_radio)
except (OSError, ValueError):
    pass

# Первый запуск этой версии: берём последние известные значения из history.json
for item in history:
    node_key = item.get("node", "unknown")
    if node_key != "unknown":
        n = nodes.setdefault(node_key, {})
        for k in ("battery", "voltage"):
            if item.get(k) is not None:
                n[k] = item[k]
        n["updated"] = time.strftime("%H:%M:%S", time.localtime(item.get("time", 0)))
    if not radio.get("_from_file"):
        if item.get("rssi") is not None:
            radio["rssi"] = item["rssi"]
        if item.get("snr") is not None:
            radio["snr"] = item["snr"]
        if item.get("rssi") is not None or item.get("snr") is not None:
            radio["src"] = "—"
            radio["updated"] = time.strftime("%d.%m %H:%M:%S", time.localtime(item.get("time", 0)))

HTML = r"""
<!doctype html>
<html lang="uk">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#070b10">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<link rel="manifest" href="/manifest.json">
<link rel="icon" type="image/png" href="/icon-192.png">
<link rel="apple-touch-icon" href="/icon-192.png">
<title>Mesh Monitor</title>
<style>
* {
    box-sizing: border-box;
}

body {
    margin: 0;
    padding: 20px;
    background: #070b10;
    color: #d8fbea;
    font-family: Arial, sans-serif;
    max-width: 1000px;
    margin-left: auto;
    margin-right: auto;
}

h1 {
    color: #5bffad;
    font-size: 30px;
    margin: 0;
    text-shadow: 0 0 14px rgba(91,255,173,.35);
}

.hero {
    background: linear-gradient(145deg, rgba(20, 33, 42, .95), rgba(10, 18, 25, .98));
    border: 1px solid #245441;
    border-radius: 16px;
    padding: 20px 22px;
    margin-bottom: 18px;
    box-shadow: 0 0 24px rgba(0, 255, 150, .08);
}

.hero-top {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px 14px;
}

.hero-tag {
    display: inline-flex;
    align-items: center;
    padding: 5px 12px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: bold;
    letter-spacing: .5px;
    color: #42d9ff;
    background: rgba(66, 217, 255, .10);
    border: 1px solid rgba(66, 217, 255, .38);
}

.hero-desc {
    color: #a8cfc0;
    font-size: 14px;
    line-height: 1.5;
    margin: 10px 0 14px;
}

.hero-badges {
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    align-items: center;
}

.pill {
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 5px 11px;
    border-radius: 999px;
    font-size: 12px;
    color: #d8fbea;
    background: #0b131b;
    border: 1px solid #20523f;
}

.pill-live {
    border-color: rgba(91, 255, 173, .45);
    color: #5bffad;
    margin-left: auto;
}

.pill-live .dot {
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: #5bffad;
    box-shadow: 0 0 8px #5bffad;
    animation: pulse 2s ease-in-out infinite;
}

.pill-live.err {
    border-color: rgba(255, 92, 92, .55);
    color: #ff5c5c;
}

.pill-live.err .dot {
    background: #ff5c5c;
    box-shadow: 0 0 8px #ff5c5c;
    animation: none;
}

@keyframes pulse {
    0%, 100% { opacity: 1; }
    50% { opacity: .35; }
}

@media (max-width: 699px) {
    .hero {
        padding: 16px;
    }

    .pill-live {
        margin-left: 0;
    }
}

h2 {
    color: #42d9ff;
    font-size: 19px;
}

p {
    color: #83a99a;
    font-size: 13px;
}

.card {
    background: linear-gradient(145deg, #14212a, #0c131a);
    border: 1px solid #20523f;
    border-radius: 14px;
    padding: 20px;
    margin: 12px 0;
    box-shadow: 0 0 16px rgba(0,255,150,.06);
    overflow-wrap: anywhere;
}

.card:hover {
    border-color: #5bffad;
}

.label {
    color: #42d9ff;
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 1.5px;
}

.value {
    color: #5bffad;
    font-size: 25px;
    font-weight: bold;
    margin-top: 10px;
    text-shadow: 0 0 10px rgba(91,255,173,.18);
}

/* Смартфон: одна колонка. Компьютер: две колонки. */
.grid {
    display: grid;
    grid-template-columns: minmax(0, 1fr);
    gap: 16px;
}

.grid .card {
    margin: 0;
    min-width: 0;
}

.card canvas {
    max-width: 100%;
    touch-action: pan-y;
}

.ctrl-row {
    display: flex;
    flex-wrap: wrap;
    gap: 14px;
    align-items: center;
    margin-top: 10px;
}

.ctrl-row select {
    margin-top: 0;
}

@media (min-width: 700px) {
    body {
        padding: 28px;
    }

    .grid {
        grid-template-columns: repeat(2, minmax(0, 1fr));
    }

    .grid .wide {
        grid-column: 1 / -1;
    }
}

@media (max-width: 480px) {
    body {
        padding: 12px;
    }

    h1 {
        font-size: 24px;
    }

    .card {
        padding: 16px;
    }

    .value {
        font-size: 22px;
    }
}

#cards {
    display: contents;
}

.section {
    grid-column: 1 / -1;
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 12px;
    flex-wrap: wrap;
    margin-top: 10px;
    padding-bottom: 6px;
    color: #58d68d;
    font-size: 18px;
    font-weight: 700;
    letter-spacing: .5px;
    border-bottom: 1px solid #20523f;
}

.sec-link {
    font-size: 13px;
    font-weight: 500;
    color: #42d9ff;
    text-decoration: none;
}

.sec-link:hover {
    text-decoration: underline;
}

.sub {
    color: #83a99a;
    font-size: 13px;
    margin-top: 8px;
    white-space: pre-line;
}

.bar {
    height: 6px;
    margin-top: 12px;
    background: #0b1117;
    border: 1px solid #20523f;
    border-radius: 4px;
    overflow: hidden;
}

.bar > span {
    display: block;
    height: 100%;
    border-radius: 3px;
    transition: width .4s;
}

#status.err {
    color: #ff5c5c;
}

select {
    margin-top: 10px;
    padding: 8px 10px;
    font-size: 14px;
    color: #d8fbea;
    background: #0c131a;
    border: 1px solid #20523f;
    border-radius: 8px;
}

.dl-row {
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    margin-top: 14px;
}

.dl-btn {
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 12px 20px;
    background: linear-gradient(135deg, #1b4d3e, #0f2d24);
    color: #5bffad;
    font-weight: bold;
    font-size: 15px;
    text-decoration: none;
    border: 1px solid #5bffad;
    border-radius: 10px;
    box-shadow: 0 0 12px rgba(91,255,173,.2);
    cursor: pointer;
    transition: transform .15s, box-shadow .15s, background .15s;
}

.dl-btn:hover {
    background: linear-gradient(135deg, #246652, #153c30);
    box-shadow: 0 0 18px rgba(91,255,173,.4);
    transform: translateY(-1px);
}

.dl-btn.secondary {
    background: linear-gradient(135deg, #162a38, #0d1821);
    color: #42d9ff;
    border-color: #42d9ff;
    box-shadow: 0 0 12px rgba(66,217,255,.15);
}

.dl-btn.secondary:hover {
    background: linear-gradient(135deg, #1e3a4d, #12222e);
    box-shadow: 0 0 18px rgba(66,217,255,.35);
}

.subtitle {
    color: #58d68d;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 4px 8px;
}

.subtitle .sub-item {
    white-space: nowrap;
}

@media (max-width: 699px) {
    .subtitle {
        flex-direction: column;
        align-items: flex-start;
        font-size: 17px;
        gap: 4px;
    }

    .subtitle .sub-sep {
        display: none;
    }
}

.ev-list {
    margin-top: 10px;
    display: flex;
    flex-direction: column;
    gap: 6px;
    max-height: 280px;
    overflow-y: auto;
}

.ev-row {
    display: flex;
    gap: 10px;
    align-items: baseline;
    font-size: 13px;
    line-height: 1.35;
    padding: 6px 10px;
    border-radius: 8px;
    background: rgba(7, 11, 16, 0.65);
    border-left: 3px solid #20523f;
}

.ev-row.ev-ok { border-left-color: #5bffad; }
.ev-row.ev-warn { border-left-color: #f1c40f; }
.ev-row.ev-err { border-left-color: #ff5c5c; }
.ev-row.ev-info { border-left-color: #42d9ff; }

.ev-time {
    color: #83a99a;
    font-family: monospace;
    font-size: 12px;
    white-space: nowrap;
}

.ev-msg {
    color: #d8fbea;
    word-break: break-word;
}
</style>
</head>
<body>
<header class="hero">
    <div class="hero-top">
        <h1>📡 Mesh Monitor</h1>
        <span class="hero-tag">Автономна моніторингова станція</span>
    </div>
    <p class="hero-desc">Автономна система моніторингу радіаційного фону (СБМ-20), мікроклімату (Heltec V4), супутників TinyGS (433 МГц), вузлів Meshtastic, мереж Reticulum та Yggdrasil і стану Raspberry Pi.</p>
    <div class="hero-badges">
        <span class="pill"><svg viewBox="0 0 24 24" width="15" height="15" style="vertical-align:-2px;flex-shrink:0" aria-hidden="true"><path d="M12 6.8C10.5 3.6 7.4 2.6 5.5 4.2c1.2 2.2 3.6 3.2 6.5 2.6z" fill="#5bffad"/><path d="M12 6.8C13.5 3.6 16.6 2.6 18.5 4.2c-1.2 2.2-3.6 3.2-6.5 2.6z" fill="#5bffad"/><circle cx="9.2" cy="10.2" r="2.7" fill="#e01b5d" stroke="#0b131b" stroke-width="0.9"/><circle cx="14.8" cy="10.2" r="2.7" fill="#e01b5d" stroke="#0b131b" stroke-width="0.9"/><circle cx="7.4" cy="14.3" r="2.6" fill="#c51a4a" stroke="#0b131b" stroke-width="0.9"/><circle cx="12" cy="13.8" r="2.8" fill="#e01b5d" stroke="#0b131b" stroke-width="0.9"/><circle cx="16.6" cy="14.3" r="2.6" fill="#c51a4a" stroke="#0b131b" stroke-width="0.9"/><circle cx="9.6" cy="18.2" r="2.5" fill="#c51a4a" stroke="#0b131b" stroke-width="0.9"/><circle cx="14.4" cy="18.2" r="2.5" fill="#c51a4a" stroke="#0b131b" stroke-width="0.9"/><circle cx="12" cy="20.4" r="2.1" fill="#e01b5d" stroke="#0b131b" stroke-width="0.9"/></svg>Raspberry Pi 3A+</span>
        <span class="pill">🌦️ Heltec V4</span>
        <span class="pill">🛰️ TinyGS 433 МГц</span>
        <span class="pill">☢️ ESP32 + СБМ-20</span>
        <span class="pill">🔐 RNS &amp; Yggdrasil</span>
        <span class="pill pill-live" id="statusPill"><span class="dot"></span><span id="status">завантаження…</span></span>
    </div>
</header>

<div class="grid">
    <div id="cards"></div>

    <div class="section">📈 Графіки</div>

    <div class="card wide">
        <div class="label">📊 Період та вигляд графіків</div>
        <div class="ctrl-row">
            <select id="periodSelect">
                <option value="21600">Останні 6 годин</option>
                <option value="86400" selected>24 години</option>
                <option value="604800">7 днів</option>
            </select>
            <select id="modeSelect">
                <option value="auto" selected>✨ Авто — найкращий вигляд для кожного графіка</option>
                <option value="band">🌫️ Коридор мін–макс + середня лінія</option>
                <option value="candles">🕯️ Свічковий графік + лінія тренду (OHLC)</option>
                <option value="line">📈 Тільки плавна лінія</option>
            </select>
        </div>
        <div class="sub">✨ Авто: температура, вологість, IAQ і радіація за добу — коридор мін–макс; тиск — свічки; радіація за 3 год, CPU, мережа і TinyGS — лінії та точки.
🌫️ Коридор — напівпрозора смуга показує, в яких межах коливалось значення, а лінія — середнє.
🟩🟨🟥 Кольорові зони на фоні (радіація, IAQ, CPU, вологість, TinyGS) — норма / підвищено / небезпечно.</div>
        <div class="dl-row" style="margin-top:10px;">
            <a id="csvRadBtn" class="dl-btn secondary" style="padding:7px 12px;font-size:13px;" href="/api/export.csv?type=radiation&period=86400">⬇️ CSV: Радіація</a>
            <a id="csvWeatherBtn" class="dl-btn secondary" style="padding:7px 12px;font-size:13px;" href="/api/export.csv?type=weather&period=86400">⬇️ CSV: Погода</a>
            <a id="csvSysBtn" class="dl-btn secondary" style="padding:7px 12px;font-size:13px;" href="/api/export.csv?type=system&period=86400">⬇️ CSV: Система Pi</a>
        </div>
    </div>

    <div class="card">
        <div class="label">🌡️ Температура °C</div>
        <canvas id="temperatureChart"></canvas>
    </div>

    <div class="card">
        <div class="label">💧 Вологість %</div>
        <canvas id="humidityChart"></canvas>
    </div>

    <div class="card">
        <div class="label"><svg viewBox="0 0 24 24" width="15" height="15" style="vertical-align:-3px;margin-right:4px" aria-hidden="true"><circle cx="12" cy="12" r="9.8" fill="#0a161e" stroke="#42d9ff" stroke-width="1.8"/><path d="M5.7 15.8A7.3 7.3 0 1 1 18.3 15.8" fill="none" stroke="#42d9ff" stroke-opacity=".55" stroke-width="1.2" stroke-linecap="round"/><line x1="12" y1="4.7" x2="12" y2="6.9" stroke="#42d9ff" stroke-width="1.4" stroke-linecap="round"/><line x1="6.4" y1="15.3" x2="8.1" y2="14.3" stroke="#42d9ff" stroke-width="1.4" stroke-linecap="round"/><line x1="17.6" y1="15.3" x2="15.9" y2="14.3" stroke="#42d9ff" stroke-width="1.4" stroke-linecap="round"/><rect x="9" y="16.9" width="6" height="1.5" rx=".75" fill="#42d9ff" fill-opacity=".75"/><line x1="10.7" y1="13.2" x2="16.5" y2="7.8" stroke="#5bffad" stroke-width="1.9" stroke-linecap="round"/><circle cx="12" cy="12" r="1.9" fill="#5bffad" stroke="#0a161e" stroke-width=".8"/></svg>Атмосферний тиск hPa</div>
        <canvas id="pressureChart"></canvas>
        <div id="pressForecast" class="sub" style="margin-top:8px;"></div>
    </div>

    <div class="card">
        <div class="label">🌿 Якість повітря IAQ</div>
        <canvas id="iaqChart"></canvas>
    </div>

    <div class="card">
        <div class="label">☢️ Радіація за 3 години, мкЗв/год</div>
        <canvas id="rad3hChart"></canvas>
    </div>

    <div class="card">
        <div class="label">☢️ Радіація за добу (24 год), мкЗв/год</div>
        <canvas id="rad24hChart"></canvas>
    </div>

    <div class="card">
        <div class="label">🔥 Температура CPU °C</div>
        <canvas id="cpuChart"></canvas>
    </div>

    <div class="card">
        <div class="label">🌐 Мережа Pi, КБ/с</div>
        <canvas id="netChart"></canvas>
    </div>

    <div class="card" id="tinygsPktCard">
        <div class="label">🛰️ TinyGS · Сигнал супутників (SNR, дБ)</div>
        <canvas id="tinygsPktChart"></canvas>
    </div>

    <div class="card" id="tinygsNoiseCard">
        <div class="label">📡 TinyGS · Шум ефіру 433 МГц (Noise Floor, dBm)</div>
        <canvas id="tinygsNoiseChart"></canvas>
    </div>

    <div class="section">📋 Журнал подій</div>

    <div class="card wide">
        <div class="label">🕒 Останні системні та сенсорні події</div>
        <div id="eventLog" class="ev-list"></div>
    </div>

    <div class="section">📱 Мобільний додаток Android</div>

    <div class="card wide">
        <div class="label">📲 Mesh Monitor для смартфона</div>
        <div class="value" style="font-size:20px;margin-top:8px;">Завантажити додаток або встановити на головний екран</div>
        <div class="sub">Нативний додаток Android (APK) автоматично перемикається між домашньою мережею Wi-Fi (192.168.0.x:8080), Tailscale VPN (100.x.x.x:8080) та хмарним доступом (your-node.example.ts.net).</div>
        <div class="dl-row">
            <a class="dl-btn" href="/MeshMonitor.apk" download="MeshMonitor.apk">⬇️ Завантажити MeshMonitor.apk (Android)</a>
            <button id="pwaInstallBtn" class="dl-btn secondary" style="display:none;" type="button">➕ Встановити Web-додаток (PWA)</button>
        </div>
    </div>
</div>

<script src="/static/chart.umd.min.js"></script>
<script src="/static/hammer.min.js"></script>
<script src="/static/chartjs-plugin-zoom.min.js"></script>
<script>
Chart.register(ChartZoom);

const REFRESH_MS = 15000;
const charts = {};
const cursor = {};
const isTouchDevice = ('ontouchstart' in window) || (navigator.maxTouchPoints > 0);
let data = {{ initial | tojson }};
let period = 86400;
let chartMode = 'auto';
let lastRequest = 0;

function modeFor(def) {
    if (def.dots) return 'line';
    return chartMode === 'auto' ? (def.auto || 'line') : chartMode;
}

// Кольорові зони норми на фоні графіка
Chart.register({
    id: 'thresholdZones',
    beforeDatasetsDraw(chart) {
        const def = chart.$def;
        if (!def || !def.zones) return;
        const area = chart.chartArea;
        const y = chart.scales.y;
        const ctx = chart.ctx;
        ctx.save();
        def.zones.forEach(z => {
            const yTop = z.to === null ? area.top : Math.max(area.top, y.getPixelForValue(z.to));
            const yBot = Math.min(area.bottom, y.getPixelForValue(z.from));
            if (yBot <= area.top || yTop >= area.bottom || yBot <= yTop) return;
            ctx.fillStyle = z.color;
            ctx.fillRect(area.left, yTop, area.right - area.left, yBot - yTop);
            if (z.to !== null && yTop > area.top + 2) {
                ctx.strokeStyle = z.line || 'rgba(255,255,255,0.25)';
                ctx.setLineDash([3, 4]);
                ctx.lineWidth = 1;
                ctx.beginPath();
                ctx.moveTo(area.left, yTop);
                ctx.lineTo(area.right, yTop);
                ctx.stroke();
                ctx.setLineDash([]);
            }
        });
        ctx.restore();
    }
});

// Коридор мін–макс: заливка між мінімумом і максимумом навколо кожної точки
Chart.register({
    id: 'minMaxBand',
    beforeDatasetsDraw(chart) {
        const def = chart.$def;
        if (!def || modeFor(def) !== 'band') return;
        const source = data[def.group];
        if (!source || !source.min || !source.max) return;
        const x = chart.scales.x;
        const y = chart.scales.y;
        const area = chart.chartArea;
        const ctx = chart.ctx;
        ctx.save();
        ctx.beginPath();
        ctx.rect(area.left, area.top, area.right - area.left, area.bottom - area.top);
        ctx.clip();
        def.datasets.forEach((d, di) => {
            if (di > 0 && def.datasets.length > 1 && d.noBand) return;
            const mins = source.min[d.key] || [];
            const maxs = source.max[d.key] || [];
            const scale = d.scale || 1;
            const alpha = di === 0 ? '33' : '1f';
            let seg = [];
            const flush = () => {
                if (seg.length > 1) {
                    ctx.beginPath();
                    seg.forEach((p, k) => k ? ctx.lineTo(p.x, p.hi) : ctx.moveTo(p.x, p.hi));
                    for (let k = seg.length - 1; k >= 0; k--) ctx.lineTo(seg[k].x, seg[k].lo);
                    ctx.closePath();
                    ctx.fillStyle = d.color + alpha;
                    ctx.fill();
                    ctx.strokeStyle = d.color + '55';
                    ctx.lineWidth = 0.8;
                    ctx.beginPath();
                    seg.forEach((p, k) => k ? ctx.lineTo(p.x, p.hi) : ctx.moveTo(p.x, p.hi));
                    ctx.stroke();
                    ctx.beginPath();
                    seg.forEach((p, k) => k ? ctx.lineTo(p.x, p.lo) : ctx.moveTo(p.x, p.lo));
                    ctx.stroke();
                }
                seg = [];
            };
            for (let i = 0; i < mins.length; i++) {
                if (mins[i] == null || maxs[i] == null) { flush(); continue; }
                seg.push({
                    x: x.getPixelForValue(i),
                    lo: y.getPixelForValue(mins[i] * scale),
                    hi: y.getPixelForValue(maxs[i] * scale)
                });
            }
            flush();
        });
        ctx.restore();
    }
});

Chart.register({
    id: 'candlestickOverlay',
    beforeDatasetsDraw(chart) {
        const def = chart.$def;
        if (!def || modeFor(def) !== 'candles') return;
        const source = data[def.group];
        if (!source || !source.candles) return;
        const primary = def.datasets[0];
        const candles = source.candles[primary.key];
        if (!candles || !candles.length) return;

        const scale = primary.scale || 1;
        const area = chart.chartArea;
        const yScale = chart.scales.y;
        const ctx = chart.ctx;
        const n = candles.length;
        const width = area.right - area.left;
        const stepPx = width / Math.max(1, n);
        const bodyWidth = Math.max(3, Math.min(12, stepPx * 0.56));

        ctx.save();
        ctx.beginPath();
        ctx.rect(area.left, area.top, width, area.bottom - area.top);
        ctx.clip();

        candles.forEach((c, idx) => {
            if (!c) return;
            const x = n === 1 ? (area.left + width / 2) : (area.left + (idx + 0.5) * stepPx);
            const o = c.o * scale;
            const h = c.h * scale;
            const l = c.l * scale;
            const cl = c.c * scale;

            const yOpen = yScale.getPixelForValue(o);
            const yClose = yScale.getPixelForValue(cl);
            const yHigh = yScale.getPixelForValue(h);
            const yLow = yScale.getPixelForValue(l);

            const isUp = cl >= o;
            const wickColor = isUp ? '#5bffad' : '#ff6b6b';
            const fillColor = isUp ? 'rgba(91, 255, 173, 0.38)' : 'rgba(255, 107, 107, 0.38)';

            // Ґнот свічки (High - Low)
            ctx.strokeStyle = wickColor;
            ctx.lineWidth = 1.4;
            ctx.beginPath();
            ctx.moveTo(x, yHigh);
            ctx.lineTo(x, yLow);
            ctx.stroke();

            // Тіло свічки (Open - Close)
            const top = Math.min(yOpen, yClose);
            const bodyH = Math.max(2, Math.abs(yClose - yOpen));
            ctx.fillStyle = fillColor;
            ctx.fillRect(x - bodyWidth / 2, top, bodyWidth, bodyH);
            ctx.strokeRect(x - bodyWidth / 2, top, bodyWidth, bodyH);
        });
        ctx.restore();
    }
});

Chart.register({
    id: 'syncCursor',
    afterDraw(chart) {
        const index = cursor[chart.$group];
        if (index === undefined || index === null) return;
        const x = chart.scales.x.getPixelForValue(index);
        const area = chart.chartArea;
        if (x < area.left || x > area.right) return;

        const ctx = chart.ctx;
        ctx.save();
        ctx.beginPath();
        ctx.moveTo(x, area.top);
        ctx.lineTo(x, area.bottom);
        ctx.lineWidth = 1;
        ctx.strokeStyle = '#ffffff';
        ctx.setLineDash([4, 4]);
        ctx.stroke();
        ctx.restore();
    }
});

const Z_OK = 'rgba(91,255,173,0.07)';
const Z_WARN = 'rgba(241,196,15,0.10)';
const Z_BAD = 'rgba(255,92,92,0.13)';
const RAD_ZONES = [
    { from: 0, to: 0.20, color: Z_OK },
    { from: 0.20, to: 0.30, color: Z_WARN, line: 'rgba(241,196,15,0.5)' },
    { from: 0.30, to: null, color: Z_BAD, line: 'rgba(255,92,92,0.6)' }
];

const chartDefs = [
    { id: 'temperatureChart', group: 'weather', auto: 'band', datasets: [
        { key: 'temperature', label: 'Температура °C', color: '#58d68d' }] },
    { id: 'humidityChart', group: 'weather', auto: 'band',
      zones: [{ from: 40, to: 60, color: Z_OK, line: 'rgba(91,255,173,0.35)' }],
      datasets: [
        { key: 'humidity', label: 'Вологість % (зелена зона — комфорт 40–60%)', color: '#3498db' }] },
    { id: 'pressureChart', group: 'weather', auto: 'candles', datasets: [
        { key: 'pressure', label: 'Тиск hPa', color: '#f1c40f' }] },
    { id: 'iaqChart', group: 'weather', auto: 'band',
      zones: [
        { from: 0, to: 100, color: Z_OK },
        { from: 100, to: 200, color: Z_WARN, line: 'rgba(241,196,15,0.5)' },
        { from: 200, to: null, color: Z_BAD, line: 'rgba(255,92,92,0.6)' }],
      datasets: [
        { key: 'iaq', label: 'IAQ', color: '#e67e22' }] },
    { id: 'rad3hChart', group: 'rad3h', auto: 'line', yStep: 0.05, zones: RAD_ZONES, datasets: [
        { key: 'usvh', label: 'Поточний мкЗв/год', color: '#5bffad', digits: 3 },
        { key: 'avg3h', label: 'Середнє 3 год мкЗв/год', color: '#f1c40f', digits: 3, noBand: true }] },
    { id: 'rad24hChart', group: 'rad24h', auto: 'band', yStep: 0.05, zones: RAD_ZONES, datasets: [
        { key: 'usvh', label: 'Поточний мкЗв/год', color: '#42d9ff', digits: 3 },
        { key: 'avg3h', label: 'Середнє 3 год мкЗв/год', color: '#ff9f43', digits: 3, noBand: true }] },
    { id: 'cpuChart', group: 'system', auto: 'line',
      zones: [
        { from: 0, to: 60, color: Z_OK },
        { from: 60, to: 70, color: Z_WARN, line: 'rgba(241,196,15,0.5)' },
        { from: 70, to: null, color: Z_BAD, line: 'rgba(255,92,92,0.6)' }],
      datasets: [
        { key: 'cpu_temp', label: 'CPU °C', color: '#ff6b6b' }] },
    { id: 'netChart', group: 'system', auto: 'line', datasets: [
        { key: 'rx', label: 'Вхід КБ/с', color: '#5bffad', scale: 1 / 1024 },
        { key: 'tx', label: 'Вихід КБ/с', color: '#42d9ff', scale: 1 / 1024 }] },
    { id: 'tinygsPktChart', group: 'tinygs_pkts', auto: 'line', dots: true,
      zones: [
        { from: -30, to: -15, color: Z_BAD, line: 'rgba(255,92,92,0.5)' },
        { from: -15, to: -10, color: Z_WARN, line: 'rgba(241,196,15,0.5)' },
        { from: -10, to: null, color: Z_OK }],
      datasets: [
        { key: 'snr_ok', label: 'CRC OK (дБ)', color: '#5bffad', digits: 2 },
        { key: 'snr_crc', label: 'CRC error (дБ)', color: '#f1c40f', digits: 2 }] },
    { id: 'tinygsNoiseChart', group: 'system', auto: 'line',
      zones: [
        { from: -150, to: -110, color: Z_OK, line: 'rgba(91,255,173,0.45)' },
        { from: -110, to: -95, color: Z_WARN, line: 'rgba(241,196,15,0.5)' },
        { from: -95, to: null, color: Z_BAD }],
      datasets: [
        { key: 'tinygs_noise', label: 'Шум ефіру 433 МГц (dBm)', color: '#a29bfe', digits: 1 }] }
];

function esc(value) {
    const map = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
    return String(value == null ? '' : value).replace(/[&<>"']/g, ch => map[ch]);
}

function formatTime(t) {
    return new Date(t * 1000).toLocaleString('uk-UA', {
        day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'
    });
}

function seriesValues(series, scale, digits) {
    if (!series) return [];
    const d = digits !== undefined ? digits : 2;
    return series.map(v => v == null ? null : Number((v * (scale || 1)).toFixed(d)));
}

const BARO_SVG = '<svg viewBox="0 0 24 24" width="15" height="15" style="vertical-align:-3px;margin-right:4px" aria-hidden="true"><circle cx="12" cy="12" r="9.8" fill="#0a161e" stroke="#42d9ff" stroke-width="1.8"/><path d="M5.7 15.8A7.3 7.3 0 1 1 18.3 15.8" fill="none" stroke="#42d9ff" stroke-opacity=".55" stroke-width="1.2" stroke-linecap="round"/><line x1="12" y1="4.7" x2="12" y2="6.9" stroke="#42d9ff" stroke-width="1.4" stroke-linecap="round"/><line x1="6.4" y1="15.3" x2="8.1" y2="14.3" stroke="#42d9ff" stroke-width="1.4" stroke-linecap="round"/><line x1="17.6" y1="15.3" x2="15.9" y2="14.3" stroke="#42d9ff" stroke-width="1.4" stroke-linecap="round"/><rect x="9" y="16.9" width="6" height="1.5" rx=".75" fill="#42d9ff" fill-opacity=".75"/><line x1="10.7" y1="13.2" x2="16.5" y2="7.8" stroke="#5bffad" stroke-width="1.9" stroke-linecap="round"/><circle cx="12" cy="12" r="1.9" fill="#5bffad" stroke="#0a161e" stroke-width=".8"/></svg>';

function renderCards() {
    const groups = [];
    let cur = null;
    data.cards.forEach(c => {
        if (c.section) {
            cur = { section: c.section, link: c.link || null, linkText: c.link_text || null, items: [] };
            groups.push(cur);
        } else {
            if (!cur) {
                cur = { section: null, link: null, linkText: null, items: [] };
                groups.push(cur);
            }
            cur.items.push(c);
        }
    });
    document.getElementById('cards').innerHTML = groups.map(g => {
        let hdr = '';
        if (g.section) {
            const lnk = g.link
                ? '<a class="sec-link" href="' + esc(g.link) + '" target="_blank" rel="noopener">' +
                  esc(g.linkText || 'Відкрити ↗') + '</a>'
                : '';
            hdr = '<div class="section"><span>' + esc(g.section) + '</span>' + lnk + '</div>';
        }
        const n = g.items.length;
        const body = g.items.map((c, idx) => {
            const cls = (n % 2 === 1 && idx === n - 1) ? 'card wide' : 'card';
            const color = c.color ? ' style="color:' + esc(c.color) + '"' : '';
            const sub = c.sub ? '<div class="sub">' + esc(c.sub) + '</div>' : '';
            const bar = c.bar
                ? '<div class="bar"><span style="width:' + Number(c.bar.pct) +
                  '%;background:' + esc(c.bar.color) + '"></span></div>'
                : '';
            const ico = c.icon === 'barometer' ? BARO_SVG : '';
            return '<div class="' + cls + '"><div class="label">' + ico + esc(c.label) + '</div>' +
                   '<div class="value"' + color + '>' + esc(c.value) + '</div>' + sub + bar + '</div>';
        }).join('');
        return hdr + body;
    }).join('');
}

function computeBounds(def, source) {
    if (!source) return {};
    let minVal = Infinity;
    let maxVal = -Infinity;
    def.datasets.forEach(d => {
        const scale = d.scale || 1;
        const arr = source[d.key] || [];
        arr.forEach(v => {
            if (typeof v === 'number') {
                const sv = v * scale;
                if (sv < minVal) minVal = sv;
                if (sv > maxVal) maxVal = sv;
            }
        });
        const mode = modeFor(def);
        if (mode === 'candles' && source.candles && source.candles[d.key]) {
            source.candles[d.key].forEach(c => {
                if (c) {
                    const l = c.l * scale;
                    const h = c.h * scale;
                    if (l < minVal) minVal = l;
                    if (h > maxVal) maxVal = h;
                }
            });
        }
        if (mode === 'band' && !d.noBand && source.min && source.max) {
            (source.min[d.key] || []).forEach(v => {
                if (typeof v === 'number' && v * scale < minVal) minVal = v * scale;
            });
            (source.max[d.key] || []).forEach(v => {
                if (typeof v === 'number' && v * scale > maxVal) maxVal = v * scale;
            });
        }
    });
    if (!isFinite(minVal) || !isFinite(maxVal)) return {};
    const pad = (maxVal - minVal) * 0.08 || (Math.abs(maxVal) * 0.05) || 0.1;
    return { suggestedMin: minVal - pad, suggestedMax: maxVal + pad };
}

function isNarrowScreen() {
    return window.innerWidth < 700;
}

function radStepFor(bounds) {
    return (bounds && bounds.suggestedMax && bounds.suggestedMax > 0.45) ? 0.1 : 0.05;
}

function applyResponsiveAxis(chart, def, bounds) {
    const narrow = isNarrowScreen();
    chart.options.aspectRatio = narrow ? 1.3 : 1.9;
    chart.options.scales.x.ticks.maxTicksLimit = narrow ? 6 : 8;
    chart.options.scales.x.ticks.font = { size: narrow ? 10 : 11 };
    const yTicks = chart.options.scales.y.ticks;
    yTicks.font = { size: narrow ? 10 : 12 };
    yTicks.padding = narrow ? 3 : 6;
    if (def.yStep) {
        yTicks.stepSize = radStepFor(bounds);
        yTicks.autoSkip = false;
        yTicks.maxTicksLimit = 12;
    } else {
        yTicks.maxTicksLimit = narrow ? 8 : 7;
        yTicks.autoSkipPadding = 2;
    }
}

function createChart(def, labels) {
    const canvas = document.getElementById(def.id);
    const bounds = computeBounds(def, data[def.group]);
    const narrow = isNarrowScreen();
    const isDots = !!def.dots;
    const chart = new Chart(canvas, {
        type: 'line',
        data: {
            labels: labels,
            datasets: def.datasets.map((d, i) => ({
                label: d.label,
                data: seriesValues((data[def.group] || {})[d.key], d.scale, d.digits),
                borderColor: d.color,
                backgroundColor: isDots ? d.color : (d.color + '18'),
                borderWidth: isDots ? 1.5 : (i === 0 ? 2.2 : 1.8),
                showLine: !isDots,
                pointStyle: isDots ? 'circle' : 'line',
                pointBackgroundColor: d.color,
                pointBorderColor: '#070b10',
                pointBorderWidth: isDots ? 1.2 : 0,
                fill: !isDots && def.datasets.length === 1 && modeFor(def) === 'line' && !def.zones,
                tension: 0.35,
                pointRadius: isDots ? (i === 0 ? 5.5 : 4.5) : (modeFor(def) === 'line' ? 1.5 : 0),
                pointHoverRadius: isDots ? 7.5 : 5,
                pointHitRadius: 24,
                spanGaps: !isDots
            }))
        },
        options: {
            responsive: true,
            aspectRatio: narrow ? 1.3 : 1.9,
            events: isTouchDevice ? ['click', 'touchstart'] : ['mousemove', 'mouseout', 'click'],
            interaction: {
                mode: 'index',
                intersect: false
            },
            onHover: (event, elements, chart) => {
                if (event.type === 'mouseout') {
                    cursor[def.group] = null;
                } else {
                    const position = chart.scales.x.getValueForPixel(event.x);
                    cursor[def.group] = Math.max(0, Math.min(
                        chart.data.labels.length - 1,
                        Math.round(position)
                    ));
                }
                Object.values(charts)
                    .filter(c => c.$group === def.group)
                    .forEach(c => c.draw());
            },
            plugins: {
                tooltip: {
                    mode: 'index',
                    intersect: false,
                    backgroundColor: 'rgba(12, 19, 26, 0.94)',
                    borderColor: '#20523f',
                    borderWidth: 1,
                    titleColor: '#42d9ff',
                    bodyColor: '#d8fbea',
                    callbacks: {
                        afterBody(items) {
                            if (!items || !items.length) return '';
                            const idx = items[0].dataIndex;
                            const src = data[def.group];
                            if (def.dots && src && src.meta && src.meta[idx]) {
                                const m = src.meta[idx];
                                const st = m.crc_ok ? '✅ CRC OK' : '⚠️ CRC error';
                                const rssi = m.rssi != null ? m.rssi + ' dBm' : '—';
                                return [
                                    'Супутник: ' + (m.sat || '—') + (m.freq ? ' (' + m.freq + ' МГц)' : ''),
                                    'RSSI: ' + rssi + ' · ' + st
                                ];
                            }
                            if (!src || modeFor(def) !== 'band' || !src.min || !src.max) return '';
                            const d0 = def.datasets[0];
                            const mn = (src.min[d0.key] || [])[idx];
                            const mx = (src.max[d0.key] || [])[idx];
                            if (mn == null || mx == null) return '';
                            const sc = d0.scale || 1;
                            const dg = d0.digits !== undefined ? d0.digits : 2;
                            return 'Діапазон: ' + (mn * sc).toFixed(dg) + ' – ' + (mx * sc).toFixed(dg);
                        }
                    }
                },
                legend: {
                    labels: {
                        color: '#ffffff',
                        usePointStyle: true,
                        pointStyle: isDots ? 'circle' : 'line',
                        pointStyleWidth: isDots ? 12 : (narrow ? 20 : 28),
                        boxHeight: isDots ? 8 : 2,
                        font: { size: narrow ? 11 : 12 }
                    }
                },
                zoom: {
                    pan: { enabled: !isTouchDevice, mode: 'x' },
                    zoom: {
                        wheel: { enabled: !isTouchDevice },
                        pinch: { enabled: false },
                        mode: 'x'
                    }
                }
            },
            scales: {
                x: {
                    ticks: { color: '#aaaaaa', maxTicksLimit: narrow ? 6 : 8, font: { size: narrow ? 10 : 11 } },
                    grid: { color: '#333333' }
                },
                y: {
                    suggestedMin: bounds.suggestedMin,
                    suggestedMax: bounds.suggestedMax,
                    ticks: {
                        color: '#aaaaaa',
                        font: { size: narrow ? 10 : 12 },
                        padding: narrow ? 3 : 6,
                        autoSkip: def.yStep ? false : true,
                        autoSkipPadding: def.yStep ? 0 : 2,
                        maxTicksLimit: def.yStep ? 12 : (narrow ? 8 : 7),
                        stepSize: def.yStep ? radStepFor(bounds) : undefined,
                        callback: def.yStep ? (v => Number(Number(v).toFixed(2))) : undefined
                    },
                    grid: { color: '#333333' }
                }
            }
        }
    });
    chart.$group = def.group;
    chart.$def = def;
    canvas.addEventListener('dblclick', () => chart.resetZoom());
    return chart;
}

function updateCharts() {
    chartDefs.forEach(def => {
        const canvas = document.getElementById(def.id);
        const cardEl = canvas ? canvas.closest('.card') : null;
        if (def.id.startsWith('tinygs') && !data.tinygs_enabled) {
            if (cardEl) cardEl.style.display = 'none';
            return;
        }
        if (cardEl) cardEl.style.display = '';
        const source = data[def.group] || { t: [] };
        const labels = (source.t || []).map(formatTime);
        const chart = charts[def.id];
        if (!chart) {
            charts[def.id] = createChart(def, labels);
            return;
        }
        if (typeof chart.isZoomedOrPanned === 'function' && chart.isZoomedOrPanned()) return;
        const bounds = computeBounds(def, source);
        chart.options.scales.y.suggestedMin = bounds.suggestedMin;
        chart.options.scales.y.suggestedMax = bounds.suggestedMax;
        applyResponsiveAxis(chart, def, bounds);
        chart.data.labels = labels;
        const isDots = !!def.dots;
        def.datasets.forEach((d, i) => {
            chart.data.datasets[i].data = seriesValues(source[d.key], d.scale, d.digits);
            chart.data.datasets[i].fill = !isDots && def.datasets.length === 1 && modeFor(def) === 'line' && !def.zones;
            chart.data.datasets[i].pointRadius = isDots ? (i === 0 ? 5.5 : 4.5) : (modeFor(def) === 'line' ? 1.5 : 0);
        });
        chart.update('none');
    });
}

let resizeTimer = null;
window.addEventListener('resize', () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(() => {
        chartDefs.forEach(def => {
            const chart = charts[def.id];
            if (!chart) return;
            const bounds = computeBounds(def, data[def.group]);
            applyResponsiveAxis(chart, def, bounds);
            chart.resize();
            chart.update('none');
        });
    }, 150);
});

function updateForecast() {
    const el = document.getElementById('pressForecast');
    if (!el) return;
    el.textContent = data.forecast
        ? ('Прогноз (6–12 год): ' + data.forecast)
        : 'Збір даних для прогнозу (потрібна історія від 1 год)…';
}

function renderEvents() {
    const el = document.getElementById('eventLog');
    if (!el) return;
    const list = data.events || [];
    if (!list.length) {
        el.innerHTML = '<div class="sub">Подій поки що немає — система працює штатно.</div>';
        return;
    }
    el.innerHTML = list.map(ev => {
        const lvl = ['ok', 'warn', 'err', 'info'].includes(ev.level) ? ev.level : 'info';
        return '<div class="ev-row ev-' + lvl + '">' +
               '<span class="ev-time">' + esc(ev.time) + '</span>' +
               '<span class="ev-msg">' + esc(ev.text) + '</span></div>';
    }).join('');
}

function setStatus(text, isError) {
    const el = document.getElementById('status');
    const pill = document.getElementById('statusPill');
    el.textContent = isError ? text : (text + ' · 15 с');
    el.className = isError ? 'err' : '';
    if (pill) pill.className = isError ? 'pill pill-live err' : 'pill pill-live';
}

async function refresh() {
    const requestId = ++lastRequest;
    try {
        const response = await fetch('/api/data?period=' + period, { cache: 'no-store' });
        if (!response.ok) throw new Error('HTTP ' + response.status);
        const fresh = await response.json();
        if (requestId !== lastRequest) return;
        data = fresh;
        renderCards();
        updateCharts();
        updateForecast();
        renderEvents();
        setStatus('оновлено ' + data.server_time, false);
    } catch (e) {
        if (requestId === lastRequest) setStatus("немає зв'язку з Pi", true);
    }
}

function updateCsvLinks() {
    const r = document.getElementById('csvRadBtn');
    const w = document.getElementById('csvWeatherBtn');
    const s = document.getElementById('csvSysBtn');
    if (r) r.href = '/api/export.csv?type=radiation&period=' + period;
    if (w) w.href = '/api/export.csv?type=weather&period=' + period;
    if (s) s.href = '/api/export.csv?type=system&period=' + period;
}

const select = document.getElementById('periodSelect');
select.addEventListener('change', () => {
    period = Number(select.value);
    try { localStorage.setItem('meshPeriod', String(period)); } catch (e) {}
    updateCsvLinks();
    Object.values(charts).forEach(c => c.resetZoom());
    refresh();
});

const modeSelect = document.getElementById('modeSelect');
if (modeSelect) {
    modeSelect.addEventListener('change', () => {
        chartMode = modeSelect.value;
        try { localStorage.setItem('meshChartMode2', chartMode); } catch (e) {}
        updateCharts();
    });
}

try {
    const saved = localStorage.getItem('meshPeriod');
    if (saved && Array.from(select.options).some(o => o.value === saved)) {
        select.value = saved;
        period = Number(saved);
    }
    const savedMode = localStorage.getItem('meshChartMode2');
    if (savedMode && modeSelect && Array.from(modeSelect.options).some(o => o.value === savedMode)) {
        modeSelect.value = savedMode;
        chartMode = savedMode;
    }
} catch (e) {}

renderCards();
updateCharts();
updateForecast();
renderEvents();
updateCsvLinks();
setStatus('оновлено ' + data.server_time, false);
if (period !== 86400) refresh();

setInterval(refresh, REFRESH_MS);
document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh();
});

let deferredPrompt = null;
const pwaBtn = document.getElementById('pwaInstallBtn');
if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
}
window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    deferredPrompt = e;
    if (pwaBtn) pwaBtn.style.display = 'inline-flex';
});
if (pwaBtn) {
    pwaBtn.addEventListener('click', async () => {
        if (!deferredPrompt) return;
        deferredPrompt.prompt();
        await deferredPrompt.userChoice;
        deferredPrompt = null;
        pwaBtn.style.display = 'none';
    });
}
</script>
</body>
</html>
"""


def default_interface():
    """Мережевий інтерфейс із маршрутом за замовчуванням (wlan0/eth0), без tailscale0 тощо."""
    try:
        with open("/proc/net/route", "r") as f:
            next(f, None)
            for line in f:
                parts = line.split()
                if len(parts) > 1 and parts[1] == "00000000":
                    return parts[0]
    except OSError:
        pass
    return None


def read_net_bytes(iface):
    """(прийнято байт, відправлено байт) для інтерфейсу з /proc/net/dev."""
    try:
        with open("/proc/net/dev", "r") as f:
            for line in f:
                name, _, data = line.partition(":")
                if name.strip() == iface:
                    fields = data.split()
                    return int(fields[0]), int(fields[8])
    except (OSError, ValueError, IndexError):
        pass
    return None


def speed_text(value):
    return "Збір даних…" if value is None else f"{fmt_size(value)}/с"


def sampler(interval=5):
    """Фоновий потік: швидкість мережі, CPU, Wi-Fi; раз на хвилину пише точку в sys_history."""
    prev_net = None
    prev_ygg = None
    prev_cpu = read_cpu_times()
    acc = {"rx": 0.0, "tx": 0.0, "n": 0}
    next_point = time.time() + SYS_SAMPLE_SECONDS
    last_save = time.time()

    tgs0 = get_tinygs(force=False)
    if tgs0 and tgs0.get("online") and isinstance(tgs0.get("noise"), (int, float)):
        if not sys_history or sys_history[-1].get("tinygs_noise") is None:
            sys_history.append({
                "time": int(time.time()),
                "cpu_temp": sys_state.get("cpu_temp"),
                "rx": None,
                "tx": None,
                "tinygs_noise": round(tgs0["noise"], 2),
            })

    while True:
        now = time.time()

        iface = default_interface()
        counters = read_net_bytes(iface) if iface else None
        if counters is None:
            net_speed.update(iface=iface, rx=None, tx=None)
            prev_net = None
        else:
            if prev_net and prev_net["iface"] == iface and now > prev_net["time"]:
                dt = now - prev_net["time"]
                net_speed.update(
                    iface=iface,
                    rx=max(0, counters[0] - prev_net["rx"]) / dt,
                    tx=max(0, counters[1] - prev_net["tx"]) / dt
                )
            prev_net = {"iface": iface, "time": now, "rx": counters[0], "tx": counters[1]}

        ygg_cnt = read_net_bytes("tun0")
        if ygg_cnt is None:
            ygg_speed.update(rx=None, tx=None, rx_total=None, tx_total=None)
            prev_ygg = None
        else:
            ygg_speed["rx_total"], ygg_speed["tx_total"] = ygg_cnt
            if prev_ygg and now > prev_ygg["time"]:
                dt = now - prev_ygg["time"]
                ygg_speed["rx"] = max(0, ygg_cnt[0] - prev_ygg["rx"]) / dt
                ygg_speed["tx"] = max(0, ygg_cnt[1] - prev_ygg["tx"]) / dt
            prev_ygg = {"time": now, "rx": ygg_cnt[0], "tx": ygg_cnt[1]}

        cpu_now = read_cpu_times()
        if cpu_now and prev_cpu and cpu_now[1] > prev_cpu[1]:
            idle_delta = cpu_now[0] - prev_cpu[0]
            total_delta = cpu_now[1] - prev_cpu[1]
            sys_state["cpu_usage"] = clamp_pct((1 - idle_delta / total_delta) * 100)
        prev_cpu = cpu_now
        sys_state["cpu_temp"] = read_cpu_temp()
        sys_state["wifi"] = read_wifi()

        if net_speed["rx"] is not None:
            acc["rx"] += net_speed["rx"]
            acc["tx"] += net_speed["tx"]
            acc["n"] += 1

        if now >= next_point:
            next_point = now + SYS_SAMPLE_SECONDS
            temp = sys_state["cpu_temp"]
            tgs = get_tinygs(force=False)
            tgs_noise = (
                round(tgs["noise"], 2)
                if (tgs and tgs.get("online") and isinstance(tgs.get("noise"), (int, float)))
                else None
            )
            sys_history.append({
                "time": int(now),
                "cpu_temp": round(temp, 1) if temp is not None else None,
                "rx": round(acc["rx"] / acc["n"]) if acc["n"] else None,
                "tx": round(acc["tx"] / acc["n"]) if acc["n"] else None,
                "tinygs_noise": tgs_noise,
            })
            sys_history[:] = sys_history[-SYS_HISTORY_MAX:]
            acc.update(rx=0.0, tx=0.0, n=0)
            if now - last_save >= SYS_SAVE_SECONDS:
                last_save = now
                save_json(SYS_HISTORY_FILE, sys_history)
            try:
                check_alerts_and_events()
            except Exception as e:
                print(f"Alert check error: {e}", flush=True)

        time.sleep(interval)


def pi_cards():
    cards = []
    mqtt_state = service_state("mosquitto")
    cards.append(card("Mosquitto MQTT", mqtt_state, color=GREEN if mqtt_state == "active" else RED))

    rns_state = service_state("rnsd")
    rns_ver = rns_version()
    rns_val = f"{rns_state} · v{rns_ver}" if rns_ver else rns_state
    rns = rns_info() if rns_state == "active" else None
    if rns:
        lines = [
            f"Інтерфейсів Up: {rns['up']}/{rns['total']} (Yggdrasil: {rns['ygg_up']}) · Клієнтів: {rns.get('tcp_clients', 0)}"
        ]
        if rns.get("tpcount") is not None:
            act_p = rns.get("actpcount")
            links_n = rns.get("alinks")
            p_str = f"Маршрутів: {rns['tpcount']}" + (f" (активних: {act_p})" if act_p is not None else "")
            if links_n is not None:
                p_str += f" · Лінків: {links_n}"
            lines.append(p_str)
        lines.append(f"Трафік RNS: ↓ {fmt_size(rns['rx'])} · ↑ {fmt_size(rns['tx'])}")
        rns_sub = "\n".join(lines)
    else:
        rns_sub = None
    cards.append(card("Reticulum rnsd", rns_val, sub=rns_sub, color=GREEN if rns_state == "active" else RED))

    if rns and rns.get("rnode"):
        rn = rns["rnode"]
        freq_str = f" · {rn['freq'] / 1e6:.3f} МГц" if isinstance(rn.get("freq"), (int, float)) else ""
        rn_val = f"{'Up' if rn['up'] else 'Down'}{freq_str}"
        rn_lines = []
        if isinstance(rn.get("air_s"), (int, float)) or isinstance(rn.get("ch_l"), (int, float)):
            air_s = f"{rn['air_s']:.1f}%" if isinstance(rn.get("air_s"), (int, float)) else "—"
            air_l = f"{rn['air_l']:.1f}%" if isinstance(rn.get("air_l"), (int, float)) else "—"
            ch_l = f"{rn['ch_l']:.1f}%" if isinstance(rn.get("ch_l"), (int, float)) else "—"
            rn_lines.append(f"Ефір: {air_s} (15с) / {air_l} (1год) · Канал: {ch_l}")
        hw = []
        if isinstance(rn.get("noise"), (int, float)):
            hw.append(f"Шум: {rn['noise']:.0f} dBm")
        if isinstance(rn.get("cpu_temp"), (int, float)):
            hw.append(f"CPU: {rn['cpu_temp']:.0f} °C")
        if isinstance(rn.get("bat"), (int, float)) and rn["bat"] > 0:
            hw.append(f"Бат.: {rn['bat']:.0f}%")
        if isinstance(rn.get("queue"), int) and rn["queue"] > 0:
            hw.append(f"Черга: {rn['queue']}")
        if hw:
            rn_lines.append(" · ".join(hw))
        cards.append(card(
            f"📡 RNode LoRa ({rn['name']})",
            rn_val,
            sub="\n".join(rn_lines) or None,
            color=GREEN if rn["up"] else RED
        ))

    ygg_state = service_state("yggdrasil")
    ygg_ver = ygg_version()
    ygg_ver_tag = f" · v{ygg_ver}" if ygg_ver else ""
    ygg = yggdrasil_info() if ygg_state == "active" else None
    y_rx_s = speed_text(ygg_speed["rx"]) if ygg_speed["rx"] is not None else "0 Б/с"
    y_tx_s = speed_text(ygg_speed["tx"]) if ygg_speed["tx"] is not None else "0 Б/с"
    if ygg:
        lat_str = f" · пінг {ygg['min_lat']:.0f} мс" if ygg.get("min_lat") else ""
        tot_rx = ygg_speed["rx_total"] if ygg_speed["rx_total"] is not None else ygg["rx"]
        tot_tx = ygg_speed["tx_total"] if ygg_speed["tx_total"] is not None else ygg["tx"]
        ygg_sub = (
            f"Пірів онлайн: {ygg['up']}/{ygg['total']}{lat_str}\n"
            f"Швидкість: ↓ {y_rx_s} · ↑ {y_tx_s}\n"
            f"Всього (tun0): ↓ {fmt_size(tot_rx)} · ↑ {fmt_size(tot_tx)}"
        )
        ygg_val = f"active{ygg_ver_tag} · {ygg['up']} peers"
    else:
        ygg_sub = f"tun0: ↓ {y_rx_s} · ↑ {y_tx_s}" if ygg_speed["rx_total"] is not None else None
        ygg_val = f"{ygg_state}{ygg_ver_tag}"
    cards.append(card("🌐 Yggdrasil Network", ygg_val, sub=ygg_sub, color=GREEN if ygg_state == "active" else RED))

    temp = sys_state["cpu_temp"]
    if temp is None:
        cards.append(card("Температура CPU", "Недоступно"))
    else:
        color = GREEN if temp < 60 else YELLOW if temp < 70 else RED
        cards.append(card("Температура CPU", f"{temp:.1f} °C", pct=temp / 85 * 100, color=color))

    mem = memory_info()
    if mem:
        used, total = mem
        pct = used / total * 100
        cards.append(card(
            "RAM", f"{used / 1048576:.0f} МБ / {total / 1048576:.0f} МБ",
            sub=f"{pct:.0f}% використано", pct=pct, bar_color=usage_color(pct)
        ))
    else:
        cards.append(card("RAM", "Недоступно"))

    cpu = sys_state["cpu_usage"]
    if cpu is None:
        cards.append(card("CPU Usage", "Збір даних…"))
    else:
        cards.append(card("CPU Usage", f"{cpu:.1f}%", pct=cpu, bar_color=usage_color(cpu)))

    disk = disk_info("/")
    if disk:
        free, total = disk
        used_pct = (total - free) / total * 100
        d_sub = f"з {fmt_size(total)} · використано {used_pct:.0f}%"
        b2 = last_backup_text()
        if b2:
            d_sub += f"\nХмарний бекап B2: {b2}"
        cards.append(card(
            "💾 Вільне місце на microSD", f"{fmt_size(free)} вільно",
            sub=d_sub,
            pct=used_pct, bar_color=usage_color(used_pct)
        ))
    else:
        cards.append(card("💾 Вільне місце на microSD", "Недоступно"))

    iface = net_speed["iface"]
    note = f" ({iface})" if iface else ""
    rx_val = speed_text(net_speed["rx"])
    tx_val = speed_text(net_speed["tx"])
    if net_speed["rx"] is None or net_speed["tx"] is None:
        traf_val = "Збір даних…"
        traf_sub = None
    else:
        traf_val = f"↓ {rx_val} · ↑ {tx_val}"
        traf_sub = f"Вхідний: {rx_val} · Вихідний: {tx_val}"
    cards.append(card(f"🌐 Трафік мережі{note}", traf_val, sub=traf_sub))

    wifi = sys_state["wifi"]
    if wifi:
        name, dbm = wifi
        pct = clamp_pct(2 * (dbm + 100))
        cards.append(card(
            "📶 Wi-Fi сигнал Pi", f"{dbm:.0f} dBm",
            sub=f"{wifi_quality(dbm)} · {name}", pct=pct, bar_color=quality_color(pct)
        ))
    else:
        cards.append(card("📶 Wi-Fi сигнал Pi", "Недоступно", sub="Wi-Fi не використовується"))

    pwr = read_power_status()
    if pwr:
        cards.append(card(
            "⚡ Живлення Pi",
            pwr["text"],
            sub=f"vcgencmd throttled = 0x{pwr['flags']:x}",
            color=pwr["color"]
        ))

    wd_state = service_state("wifi-watchdog.timer")
    now_m = time.monotonic()
    with _rl_lock:
        active_bans = sum(1 for ts in _rl_bans.values() if ts > now_m)
        f_blk = _funnel_stats["blocked"]
        f_rl = _funnel_stats["rate_limited"]
        f_bad = _funnel_stats["bad_req"]
    tot_rej = f_blk + f_rl + f_bad
    cards.append(card(
        "🛡️ Захист Funnel & Watchdog",
        f"Відбито: {tot_rej}" if tot_rej else "Активний",
        sub=(
            f"Блок: {f_blk} · 429: {f_rl} · 405/400: {f_bad} · Банів: {len(STATIC_BLOCKED_IPS)}+{active_bans}\n"
            f"Wi-Fi Watchdog: {wd_state} · Telegram: {'ON' if (TG_BOT_TOKEN and TG_CHAT_ID) else 'OFF'}"
        ),
        color=GREEN if wd_state == "active" else YELLOW
    ))

    ls = read_load_swap()
    if ls:
        l1, l5, l15 = ls["l1"], ls["l5"], ls["l15"]
        l_col = GREEN if l1 < 2.0 else YELLOW if l1 < 3.5 else RED
        verdict = "Спокійно" if l1 < 2.0 else "Підвищено" if l1 < 3.5 else "Перевантаження"
        if ls["swap_total"] > 0:
            sw_pct = ls["swap_used"] / ls["swap_total"] * 100
            sw_str = f"Swap: {fmt_size(ls['swap_used'])} / {fmt_size(ls['swap_total'])} ({sw_pct:.0f}%)"
        else:
            sw_str = "Swap: вимкнено"
        cards.append(card(
            "📊 Навантаження Pi (4 ядра) · Swap",
            f"{l1:.2f} / 4 · {verdict}",
            sub=f"Черга задач CPU (1/5/15 хв): {l1:.2f} / {l5:.2f} / {l15:.2f}\nНорма < 2.0 · Перевантаження > 4.0 · {sw_str}",
            pct=clamp_pct(l1 / 4.0 * 100),
            color=l_col, bar_color=l_col
        ))
    else:
        cards.append(card("📊 Навантаження Pi (4 ядра) · Swap", "Недоступно"))

    cards.append(card("Час роботи", uptime_text()))
    return cards


def node_cards():
    cards = []
    for node_id, node in list(nodes.items())[-3:]:
        battery = node.get("battery")
        voltage = node.get("voltage")
        parts = []
        pct = None
        if isinstance(battery, (int, float)):
            if battery > 100:
                parts.append("Зовнішнє живлення")
            else:
                parts.append(f"{battery:.0f}%")
                pct = battery
        if isinstance(voltage, (int, float)):
            parts.append(f"{voltage:.2f} V")
        cards.append(card(
            f"🔋 Вузол {node_id}", " · ".join(parts) or "—",
            sub=f"Останній зв'язок: {node.get('updated', '—')}",
            pct=pct, bar_color=quality_color(pct) if pct is not None else None
        ))

    rssi = radio.get("rssi")
    snr = radio.get("snr")
    heard = f"від {radio.get('src', '—')} · {radio.get('updated', '—')}" if radio else "ще не було пакетів"
    if isinstance(rssi, (int, float)):
        pct = (rssi + 120) / 90 * 100
        cards.append(card(
            "📻 Радіо · RSSI", f"{rssi:.0f} dBm",
            sub=f"{rssi_quality(rssi)} · {heard}", pct=pct, bar_color=quality_color(pct)
        ))
    else:
        cards.append(card("📻 Радіо · RSSI", "—", sub=heard))
    if isinstance(snr, (int, float)):
        pct = (snr + 20) / 30 * 100
        cards.append(card(
            "📻 Радіо · SNR", f"{snr:.2f} dB",
            sub=snr_quality(snr), pct=pct, bar_color=quality_color(pct)
        ))
    else:
        cards.append(card("📻 Радіо · SNR", "—", sub=heard))

    _, _, w_age, w_off = sensor_silence_info()
    if w_off:
        cards.append(card(
            "🕒 Остання телеметрія",
            f"⚠️ Тиша {w_age} хв",
            sub=f"Останній пакет: {telemetry['updated']}",
            color=RED if (w_age or 0) >= 120 else YELLOW
        ))
    else:
        sub_t = f"Оновлено {w_age} хв тому" if w_age is not None else None
        cards.append(card("🕒 Остання телеметрія", telemetry["updated"], sub=sub_t))
    return cards


def weather_cards(rows):
    cards = [
        card("Температура повітря", telemetry["temperature"], sub=day_range(rows, "temperature", "°C")),
        card("Вологість", telemetry["humidity"], sub=day_range(rows, "humidity", "%")),
        card("Тиск", telemetry["pressure"], sub=day_range(rows, "pressure", "hPa")),
        barometer_card(rows),
    ]

    iaq = last_value(rows, "iaq")
    if iaq is None:
        cards.append(card("Якість повітря IAQ", telemetry["iaq"]))
    else:
        label, color = iaq_level(iaq)
        cards.append(card("Якість повітря IAQ", telemetry["iaq"], sub=label, color=color))

    dp_row = next(
        (r for r in reversed(rows)
         if isinstance(r.get("temperature"), (int, float))
         and isinstance(r.get("humidity"), (int, float))),
        None
    )
    dp = dew_point(dp_row["temperature"], dp_row["humidity"]) if dp_row else None
    if dp is None:
        cards.append(card("Точка роси", "Нет данных"))
    else:
        cards.append(card("Точка роси", f"{dp:.2f} °C", sub=dew_comfort(dp)))

    at = apparent_temp(dp_row["temperature"], dp_row["humidity"]) if dp_row else None
    ah = abs_humidity(dp_row["temperature"], dp_row["humidity"]) if dp_row else None
    if at is not None:
        ah_str = f"\nАбсолютна вологість: {ah:.1f} г/м³" if ah is not None else ""
        cards.append(card(
            "🌡️ Відчувається як",
            f"{at:.1f} °C",
            sub=f"{apparent_comfort(at)}{ah_str}"
        ))
    else:
        cards.append(card("🌡️ Відчувається як", "Немає даних"))

    cards.append(comfort_index_card(dp_row, iaq))
    return cards


def radiation_cards(rows):
    usvh = radiation.get("usvh")
    avg3h = radiation.get("avg3h")
    cpm = radiation.get("cpm")
    bat = radiation.get("battery")
    volt = radiation.get("voltage")
    rssi = radiation.get("rssi")
    updated = radiation.get("updated", "Очікування даних")

    status_text, rad_col = rad_level(usvh)
    range_sub = day_range(rows, "usvh", "мкЗв/год", digits=3)
    sub_now = "\n".join(filter(None, [status_text, range_sub]))
    now_pct = (usvh / 0.30) * 100 if isinstance(usvh, (int, float)) else None

    _, avg_col = rad_level(avg3h)
    avg_pct = (avg3h / 0.30) * 100 if isinstance(avg3h, (int, float)) else None

    cards = [
        card(
            "☢️ Поточний фон",
            f"{usvh:.3f} мкЗв/год" if isinstance(usvh, (int, float)) else "Очікування даних",
            sub=sub_now, pct=now_pct, color=rad_col, bar_color=rad_col
        ),
        card(
            "📊 Середнє за 3 години",
            f"{avg3h:.3f} мкЗв/год" if isinstance(avg3h, (int, float)) else "Очікування даних",
            sub="Усереднення за останні 180 хв", pct=avg_pct, color=avg_col, bar_color=avg_col
        ),
        card(
            "⚡ Імпульси (CPM)",
            f"{int(round(cpm))} імп/хв" if isinstance(cpm, (int, float)) else "—",
            sub=day_range(rows, "cpm", "CPM", digits=0) or "Трубка СБМ-20 (GGreg20)"
        ),
    ]

    an = radiation_analytics(rows)
    if an and an["annual_msv"] is not None:
        ann = an["annual_msv"]
        ann_col = GREEN if ann < 2.5 else YELLOW if ann < 5.0 else RED
        ann_label = "Норма" if ann < 2.5 else "Підвищено" if ann < 5.0 else "Небезпечно"
        an_lines = ["Природна норма: до 2.5 мЗв/рік (1 мЗв = 1000 мкЗв)"]
        avg_parts = []
        if an["avg24"] is not None:
            avg_parts.append(f"24 год: {an['avg24']:.3f}")
        if an["avg7d"] is not None:
            avg_parts.append(f"7 дн: {an['avg7d']:.3f}")
        if avg_parts:
            an_lines.append("Сер. " + " · ".join(avg_parts) + " мкЗв/год")
        if an["peak_val"] is not None:
            an_lines.append(f"Пік 24 год: {an['peak_val']:.3f} о {an['peak_time']}")
        cards.append(card(
            "📈 Аналітика радіації",
            f"~{ann:.2f} мЗв/рік · {ann_label}",
            sub="\n".join(an_lines),
            color=ann_col
        ))
    else:
        cards.append(card("📈 Аналітика радіації", "Збір даних…"))

    cards.append(radiation_week_card(rows))

    bat_parts = []
    bat_pct = None
    if isinstance(bat, (int, float)):
        bat_parts.append(f"{int(round(bat))}%")
        bat_pct = bat
    if isinstance(volt, (int, float)):
        bat_parts.append(f"{volt:.2f} V")
    eta = battery_eta_text(rows)
    bat_sub = f"TTGO T-Display LiPo\n{eta}" if eta else "TTGO T-Display LiPo"
    cards.append(card(
        "🔋 Батарея дозиметра",
        " · ".join(bat_parts) or "—",
        sub=bat_sub,
        pct=bat_pct,
        bar_color=quality_color(bat_pct) if bat_pct is not None else None
    ))

    if isinstance(rssi, (int, float)):
        w_pct = clamp_pct(2 * (rssi + 100))
        cards.append(card(
            "📶 Wi-Fi дозиметра",
            f"{int(round(rssi))} dBm",
            sub=wifi_quality(rssi),
            pct=w_pct,
            bar_color=quality_color(w_pct)
        ))
    else:
        cards.append(card("📶 Wi-Fi дозиметра", "—", sub="Очікування пакета MQTT"))

    rad_age, rad_off, _, _ = sensor_silence_info()
    if rad_off:
        cards.append(card(
            "🕒 Останнє оновлення радіації",
            f"⚠️ Тиша {rad_age} хв",
            sub=f"Останній пакет: {updated} · geiger/telemetry",
            color=RED if (rad_age or 0) >= 60 else YELLOW
        ))
    else:
        r_sub = f"Оновлено {rad_age} хв тому · geiger/telemetry" if rad_age is not None else "Топік: geiger/telemetry"
        cards.append(card("🕒 Останнє оновлення радіації", updated, sub=r_sub))
    return cards


def tinygs_cards():
    """4 картки секції TinyGS (433 МГц): станція, супутник, модем, останній пакет."""
    t = get_tinygs(force=False)
    if not t:
        return []

    if t.get("online"):
        radio_st = t.get("radio", "—")
        mqtt_st = t.get("mqtt", "—")
        st_ok = radio_st.upper() == "READY" and mqtt_st.upper() == "CONNECTED"
        st_col = GREEN if st_ok else YELLOW
        st_val = f"Онлайн · {radio_st}"
        wifi = t.get("wifi_rssi")
        w_pct = clamp_pct(2 * (wifi + 100)) if isinstance(wifi, (int, float)) else None
        wifi_txt = f"Wi-Fi {int(round(wifi))} dBm" if isinstance(wifi, (int, float)) else "Wi-Fi —"
        st_sub = (
            f"{t.get('station', 'TinyGS')} · v{t.get('fw', '?')}\n"
            f"MQTT: {mqtt_st} · {wifi_txt} · {TINYGS_HOST}"
        )
        c1 = card(
            "🛰️ Станція TinyGS",
            st_val,
            sub=st_sub,
            pct=w_pct,
            color=st_col,
            bar_color=quality_color(w_pct) if w_pct is not None else None
        )

        sat = t.get("sat") or "—"
        el_deg = t.get("el_deg")
        above = isinstance(el_deg, (int, float)) and el_deg > 0
        sat_col = GREEN if above else None
        az_el = t.get("az_el") or "—"
        el_note = " (над горизонтом!)" if above else ""
        sat_lines = [f"Азимут / кут: {az_el}{el_note}"]
        if t.get("lat_lon"):
            sat_lines.append(f"Позиція: {t['lat_lon']}")
        dop = (t.get("doppler") or "").strip()
        if dop and dop != "-":
            sat_lines.append(f"Доплер: {dop}")
        c2 = card("📡 Супутник у прийомі", sat, sub="\n".join(sat_lines), color=sat_col)

        mod = t.get("mod") or "LoRa"
        freq = t.get("freq") or "433"
        p1, p2, bw = t.get("p1", "—"), t.get("p2", "—"), t.get("bw", "—")
        if mod.lower() == "lora":
            m_params = f"SF{p1} · CR{p2} · BW {bw} кГц"
        else:
            m_params = f"Bitrate {p1} · Dev {p2} · BW {bw} кГц"
        noise = t.get("noise")
        noise_txt = f"Шум ефіру: {noise:.2f} dBm" if isinstance(noise, (int, float)) else "Шум ефіру: —"
        c3 = card("📻 Модем 433 МГц (SX1262)", f"{freq} МГц · {mod}", sub=f"{m_params}\n{noise_txt}")
    else:
        c1 = card("🛰️ Станція TinyGS", "Офлайн", sub=f"Немає відповіді від {TINYGS_HOST}", color=RED)
        c2 = card("📡 Супутник у прийомі", "—", sub="Станція тимчасово недоступна")
        c3 = card("📻 Модем 433 МГц (SX1262)", "—", sub="Очікування підключення")

    lp = t.get("last_pkt")
    p_tot = t.get("packets_total", 0)
    p_day = t.get("packets_today", 0)
    if isinstance(lp, dict):
        p_sat = lp.get("sat") or "—"
        p_time = f"{lp.get('date', '')} {lp.get('time', '')}".strip()
        p_freq = lp.get("freq") or "433"
        p_note = (lp.get("note") or "").strip()
        has_crc = "crc" in p_note.lower()
        p_col = YELLOW if has_crc else GREEN
        p_lines = [
            f"{p_freq} МГц · RSSI {lp.get('rssi', '—')} dBm · SNR {lp.get('snr', '—')} дБ",
            f"Δf: {lp.get('ferr', '—')} · Сьогодні: {p_day} · Всього: {p_tot}",
        ]
        if p_note:
            p_lines.append(p_note)
        c4 = card("📦 Останній пакет TinyGS", f"{p_sat} · {p_time}", sub="\n".join(p_lines), color=p_col)
    else:
        c4 = card(
            "📦 Останній пакет TinyGS",
            "Очікування пакета…",
            sub=f"Після перезапуску станції ще не прийнято\nСьогодні: {p_day} · Всього: {p_tot}"
        )
    return [c1, c2, c3, c4]


def build_cards():
    """Порядок на сторінці: Raspberry Pi -> нода Meshtastic -> погода -> радіація -> TinyGS."""
    rows = list(weather_history)
    rad_rows = list(rad_history)
    res = (
        [{"section": "🖥️ Raspberry Pi"}] + pi_cards()
        + [{"section": "📻 Нода Meshtastic"}] + node_cards()
        + [{"section": "🌦️ Погода"}] + weather_cards(rows)
        + [{"section": "☢️ Радіація (СБМ-20)"}] + radiation_cards(rad_rows)
    )
    if TINYGS_HOST:
        sec = {"section": "🛰️ TinyGS · Супутники 433 МГц"}
        if TINYGS_STATION_URL:
            sec["link"] = TINYGS_STATION_URL
            sec["link_text"] = "Станція на app.tinygs.com ↗"
        res += [sec] + tinygs_cards()
    return res


PERIODS = (21600, 86400, 604800)
DEFAULT_PERIOD = 86400


def parse_period(value):
    try:
        period = int(value)
    except (TypeError, ValueError):
        return DEFAULT_PERIOD
    return period if period in PERIODS else DEFAULT_PERIOD


def build_payload(period):
    now = time.time()
    since = now - period
    rad_list = list(rad_history)
    w_rows = list(weather_history)
    trend = pressure_trend(w_rows)
    with _events_lock:
        ev_list = list(reversed(events[-20:]))
    with _tinygs_lock:
        tgs_pts = [p for p in tinygs_packets if isinstance(p.get("time"), (int, float)) and p["time"] >= since]
    return {
        "cards": build_cards(),
        "events": ev_list,
        "weather": bucketize(w_rows, since, ("temperature", "humidity", "pressure", "iaq")),
        "forecast": trend["forecast"] if trend else None,
        "rad3h": bucketize(rad_list, now - 3 * 3600, ("usvh", "avg3h", "cpm"), max_points=180, digits=3),
        "rad24h": bucketize(rad_list, now - 86400, ("usvh", "avg3h", "cpm"), max_points=400, digits=3),
        "system": bucketize(list(sys_history), since, ("cpu_temp", "rx", "tx", "tinygs_noise")),
        "tinygs_enabled": bool(TINYGS_HOST),
        "tinygs_pkts": {
            "t": [p["time"] for p in tgs_pts],
            "snr_ok": [p.get("snr") if p.get("crc_ok") else None for p in tgs_pts],
            "snr_crc": [p.get("snr") if not p.get("crc_ok") else None for p in tgs_pts],
            "meta": [
                {
                    "sat": p.get("sat", "—"),
                    "freq": p.get("freq", ""),
                    "rssi": p.get("rssi"),
                    "snr": p.get("snr"),
                    "crc_ok": bool(p.get("crc_ok")),
                }
                for p in tgs_pts
            ],
        },
        "period": period,
        "server_time": time.strftime("%H:%M:%S")
    }


def on_connect(client, userdata, flags, rc):
    if rc == 0:
        print("MQTT connected", flush=True)
        client.subscribe("msh/+/+/json/#")
        client.subscribe("geiger/#")
    else:
        print(f"MQTT connect failed, rc={rc} (5 = неверный логин/пароль)", flush=True)


def handle_geiger_message(topic, payload):
    now = time.time()
    usvh = payload.get("usvh")
    avg3h = payload.get("avg3h")
    cpm = payload.get("cpm")
    bat = payload.get("battery")
    volt = payload.get("voltage")
    rssi = payload.get("rssi")
    alarm = bool(payload.get("alarm", False))

    if isinstance(usvh, (int, float)):
        radiation["usvh"] = round(float(usvh), 4)
    if isinstance(avg3h, (int, float)):
        radiation["avg3h"] = round(float(avg3h), 4)
    if isinstance(cpm, (int, float)):
        radiation["cpm"] = float(cpm)
    if isinstance(bat, (int, float)):
        radiation["battery"] = int(round(bat))
    if isinstance(volt, (int, float)):
        radiation["voltage"] = round(float(volt), 2)
    if isinstance(rssi, (int, float)):
        radiation["rssi"] = int(round(rssi))
    radiation["alarm"] = alarm
    radiation["updated"] = time.strftime("%H:%M:%S")
    radiation["ts"] = int(now)

    save_json(RAD_FILE, radiation)

    if isinstance(usvh, (int, float)) or isinstance(cpm, (int, float)):
        entry = {
            "time": int(now),
            "usvh": radiation["usvh"],
            "avg3h": radiation["avg3h"],
            "cpm": radiation["cpm"],
        }
        if isinstance(radiation.get("battery"), (int, float)):
            entry["bat"] = radiation["battery"]
        if isinstance(radiation.get("voltage"), (int, float)):
            entry["volt"] = radiation["voltage"]
        rad_history.append(entry)
        rad_history[:] = rad_history[-10080:]
        save_json(RAD_HISTORY_FILE, rad_history)

    print(
        f"GEIGER {topic} usvh={radiation['usvh']} avg3h={radiation['avg3h']} "
        f"cpm={radiation['cpm']} bat={radiation['battery']}%",
        flush=True
    )


def on_message(client, userdata, msg):
    global last_seen
    try:
        if msg.topic.startswith("geiger/"):
            payload = json.loads(msg.payload.decode("utf-8"))
            if isinstance(payload, dict):
                handle_geiger_message(msg.topic, payload)
            return

        if "/json/" not in msg.topic:
            return
        payload = json.loads(msg.payload.decode("utf-8"))
        if not isinstance(payload, dict):
            return
        print(
            f"MQTT {msg.topic} type={payload.get('type')} from={payload.get('from')} "
            f"rssi={payload.get('rssi')} snr={payload.get('snr')}",
            flush=True
        )

        def find_value(obj, keys):
            if isinstance(obj, dict):
                for key, value in obj.items():
                    if key.lower() in keys and isinstance(value, (int, float)):
                        return value
                for value in obj.values():
                    result = find_value(value, keys)
                    if result is not None:
                        return result
            elif isinstance(obj, list):
                for value in obj:
                    result = find_value(value, keys)
                    if result is not None:
                        return result
            return None

        values = {
            "temperature": find_value(payload, {"temperature", "temp"}),
            "humidity": find_value(payload, {"relative_humidity", "humidity"}),
            "pressure": find_value(payload, {"barometric_pressure", "pressure"}),
            "iaq": find_value(payload, {"iaq", "air_quality_index"})
        }

        # "!xxxxxxxx" в топике — шлюз (ваша нода, выгружающая в MQTT); "from" в JSON — кто создал пакет.
        gateway_id = next(
            (p for p in msg.topic.split("/") if p.startswith("!")),
            None
        ) or payload.get("sender")
        sender = payload.get("from")
        from_id = node_hex(sender) if isinstance(sender, int) else None
        is_own = from_id is None or from_id == gateway_id

        battery = find_value(payload, {
            "batterylevel", "battery_level"
        })
        # Телеметрия бывает двух видов: параметры устройства (батарея) и данные датчиков (температура и т.д.).
        # "voltage" есть в обоих, и значение из пакета датчиков затирало напряжение батареи — берём только из пакета устройства.
        inner = payload.get("payload")
        is_sensor_packet = isinstance(inner, dict) and any(
            k in inner for k in (
                "temperature", "relative_humidity", "barometric_pressure",
                "gas_resistance", "iaq", "lux", "current"
            )
        )
        voltage = None if is_sensor_packet else find_value(payload, {
            "voltage", "battery_voltage"
        })
        if voltage is not None and voltage <= 0:
            voltage = None  # 0 В = нода не измеряет напряжение (например, питание по USB без батареи)
        if payload.get("type") == "telemetry":
            print(
                f"TELEMETRY from={from_id} keys={sorted(inner) if isinstance(inner, dict) else None} "
                f"battery={battery} voltage={voltage}",
                flush=True
            )
        # RSSI/SNR берём только с верхнего уровня пакета (во вложенных neighborinfo/traceroute чужие snr).
        # Прошивка добавляет их только для пакетов, принятых по радио.
        rssi = payload.get("rssi", payload.get("rx_rssi"))
        snr = payload.get("snr", payload.get("rx_snr"))
        if not isinstance(rssi, (int, float)):
            rssi = None
        if not isinstance(snr, (int, float)):
            snr = None

        # Радио: сигнал последнего принятого пакета (от любой ноды, которую слышит ваша).
        radio_changed = False
        if rssi is not None and -200 <= float(rssi) <= 0:
            radio["rssi"] = rssi
            radio_changed = True
        if snr is not None and -30 <= float(snr) <= 30:
            radio["snr"] = snr
            radio_changed = True
        if radio_changed:
            radio["src"] = from_id or "—"
            radio["updated"] = time.strftime("%d.%m %H:%M:%S")
            radio["_from_file"] = True
            save_json(RADIO_FILE, radio)

        # Батарея/напряжение — только из пакетов самой вашей ноды, чтобы чужие не перезаписывали.
        if gateway_id and is_own:
            node = nodes.setdefault(gateway_id, {})
            if battery is not None:
                node["battery"] = battery
            if voltage is not None:
                node["voltage"] = voltage
            node["updated"] = time.strftime("%H:%M:%S")

            history.append({
                "time": time.time(),
                "node": gateway_id,
                "battery": battery,
                "voltage": voltage,
                "rssi": rssi,
                "snr": snr
            })
            history[:] = history[-500:]
            save_json(HISTORY_FILE, history)
        if any(v is not None for v in values.values()):
            if values["temperature"] is not None:
                telemetry["temperature"] = f'{values["temperature"]:.2f} °C'
            if values["humidity"] is not None:
                telemetry["humidity"] = f'{values["humidity"]:.2f} %'
            if values["pressure"] is not None:
                telemetry["pressure"] = f'{values["pressure"]:.2f} hPa'
            if values["iaq"] is not None:
                telemetry["iaq"] = str(values["iaq"])
            telemetry["updated"] = time.strftime("%H:%M:%S")
            weather_history.append({
                  "time": time.time(),
                  "temperature": values["temperature"],
                  "humidity": values["humidity"],
                  "pressure": values["pressure"],
                  "iaq": values["iaq"]
              })
            weather_history[:] = weather_history[-10080:]
            save_json(WEATHER_HISTORY_FILE, weather_history)
            save_json(TELEMETRY_FILE, telemetry)
            last_seen = time.time()
    except Exception as e:
        print(f"MQTT message error: {e}", flush=True)

def mqtt_worker():
    client = mqtt.Client()
    client.username_pw_set(MQTT_USER, os.environ.get("MQTT_PASSWORD", ""))
    client.on_connect = on_connect
    client.on_message = on_message
    while True:
        try:
            client.connect(MQTT_HOST, MQTT_PORT, 60)
            client.loop_forever()
        except Exception:
            time.sleep(5)

# ---------- захист Tailscale Funnel та кешування відповідей ----------
STATIC_BLOCKED_IPS = set() | {
    ip.strip() for ip in os.environ.get("BLOCKED_IPS", "").split(",") if ip.strip()
}
FUNNEL_BAN_SECONDS = 86400  # автобан на 24 години (добу)
_rl_lock = threading.Lock()
_rl_hits = {}       # (ip, bucket) -> deque[timestamps]
_rl_strikes = {}    # ip -> (count, last_ts)
_rl_bans = {}       # ip -> unban_ts
_funnel_stats = {"blocked": 0, "rate_limited": 0, "bad_req": 0}

_cache_lock = threading.Lock()
_data_cache = {}    # period -> (ts, payload_dict, json_bytes)
_notify_cache = {"ts": 0.0, "body": None}
_csv_cache = {}     # (kind, period) -> (ts, csv_bytes)


def _client_ip():
    remote = request.remote_addr or ""
    if remote in ("127.0.0.1", "::1"):
        xff = request.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
    return remote


def _is_funnel_request():
    if request.headers.get("Tailscale-Funnel-Request"):
        return True
    if (request.remote_addr or "") in ("127.0.0.1", "::1") and request.headers.get("X-Forwarded-For"):
        ip = _client_ip()
        if not (ip.startswith("192.168.") or ip.startswith("10.") or ip.startswith("100.") or ip == "127.0.0.1"):
            return True
    return False


def _record_strike(ip, now, reason):
    cnt, last_ts = _rl_strikes.get(ip, (0, 0.0))
    if now - last_ts > 300:
        cnt = 0
    cnt += 1
    _rl_strikes[ip] = (cnt, now)
    if cnt >= 8:
        if len(_rl_bans) > 1000:
            for k in [k for k, ts in _rl_bans.items() if ts <= now]:
                _rl_bans.pop(k, None)
        _rl_bans[ip] = now + FUNNEL_BAN_SECONDS
        _rl_strikes.pop(ip, None)
        print(f"FUNNEL BAN ip={ip} for {FUNNEL_BAN_SECONDS}s ({reason})", flush=True)
        threading.Thread(
            target=log_event,
            args=(f"🛡️ Funnel автобан IP {ip} на 24 год ({reason})",),
            kwargs={"level": "warn", "tg": False},
            daemon=True,
        ).start()


@app.before_request
def guard_funnel():
    funnel = _is_funnel_request()
    ip = _client_ip()
    now = time.monotonic()

    if request.method not in ("GET", "HEAD"):
        if funnel:
            with _rl_lock:
                _funnel_stats["bad_req"] += 1
                if ip not in STATIC_BLOCKED_IPS and _rl_bans.get(ip, 0.0) <= now:
                    _record_strike(ip, now, f"method={request.method} {request.path}")
        return Response("Method Not Allowed", status=405)

    if not funnel:
        return None

    if ip in STATIC_BLOCKED_IPS:
        with _rl_lock:
            _funnel_stats["blocked"] += 1
        return Response("Forbidden", status=403)

    path = request.path or "/"
    if path == "/api/export.csv":
        bucket, limit = "csv", 6
    elif path.startswith("/static/") or path in ("/icon-192.png", "/icon-512.png", "/manifest.json", "/sw.js"):
        bucket, limit = "static", 60
    else:
        bucket, limit = "api", 30

    with _rl_lock:
        if _rl_bans.get(ip, 0.0) > now:
            _funnel_stats["rate_limited"] += 1
            return Response("Too Many Requests", status=429, headers={"Retry-After": "60"})
        if ip in _rl_bans:
            _rl_bans.pop(ip, None)

        if len(_rl_hits) > 500:
            cutoff = now - 60.0
            for k in [k for k, dq in _rl_hits.items() if not dq or dq[-1] < cutoff]:
                _rl_hits.pop(k, None)

        dq = _rl_hits.setdefault((ip, bucket), deque())
        cutoff = now - 60.0
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= limit:
            _funnel_stats["rate_limited"] += 1
            _record_strike(ip, now, f"rate {bucket} {path}")
            return Response("Too Many Requests", status=429, headers={"Retry-After": "60"})
        dq.append(now)

    return None


def get_cached_payload(period, ttl=10.0):
    now = time.monotonic()
    with _cache_lock:
        entry = _data_cache.get(period)
        if entry and now - entry[0] < ttl:
            return entry[1], entry[2]
    payload = build_payload(period)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with _cache_lock:
        _data_cache[period] = (time.monotonic(), payload, body)
    return payload, body


@app.route("/")
def index():
    payload, _ = get_cached_payload(DEFAULT_PERIOD)
    return render_template_string(HTML, initial=payload)


@app.route("/api/data")
def api_data():
    period = parse_period(request.args.get("period"))
    _, body = get_cached_payload(period)
    return Response(body, mimetype="application/json; charset=utf-8", headers={"Cache-Control": "no-store"})


@app.route("/api/notify")
def api_notify():
    """Компактні дані для сповіщення та віджета Android."""
    now = time.monotonic()
    with _cache_lock:
        if _notify_cache["body"] is not None and now - _notify_cache["ts"] < 5.0:
            return Response(
                _notify_cache["body"],
                mimetype="application/json; charset=utf-8",
                headers={"Cache-Control": "no-store"}
            )
    usvh = radiation.get("usvh")
    status_text, _ = rad_level(usvh)
    rows = list(weather_history)
    trend = pressure_trend(rows)
    pressure = last_value(rows, "pressure")
    temp = last_value(rows, "temperature")
    hum = last_value(rows, "humidity")
    iaq = last_value(rows, "iaq")
    cpu_t = sys_state.get("cpu_temp")
    rad_bat = radiation.get("battery")
    node_bats = [
        n.get("battery") for n in nodes.values()
        if isinstance(n.get("battery"), (int, float)) and n.get("battery") <= 100
    ]
    min_node_bat = min(node_bats) if node_bats else None
    low_bat = None
    if isinstance(rad_bat, (int, float)) and rad_bat < 15:
        low_bat = int(round(rad_bat))
    elif min_node_bat is not None and min_node_bat < 15:
        low_bat = int(round(min_node_bat))

    storm = bool(trend and trend.get("delta") is not None and trend["delta"] <= -3.5)
    cpu_hot = bool(isinstance(cpu_t, (int, float)) and cpu_t >= 75.0)
    rad_age, rad_off, w_age, w_off = sensor_silence_info()
    off_parts = []
    if rad_off:
        off_parts.append(f"дозиметр ({rad_age} хв)")
    if w_off:
        off_parts.append(f"погода ({w_age} хв)")
    out = {
        "usvh": usvh,
        "avg3h": radiation.get("avg3h"),
        "rad_status": status_text,
        "alarm": isinstance(usvh, (int, float)) and usvh >= 0.30,
        "storm_alert": storm,
        "cpu_alert": cpu_hot,
        "bat_alert": low_bat is not None,
        "offline_alert": bool(off_parts),
        "rad_offline": rad_off,
        "weather_offline": w_off,
        "offline_text": ", ".join(off_parts),
        "low_bat_pct": low_bat,
        "cpu_temp": round(cpu_t, 1) if isinstance(cpu_t, (int, float)) else None,
        "temperature": round(temp, 1) if isinstance(temp, (int, float)) else None,
        "humidity": round(hum, 0) if isinstance(hum, (int, float)) else None,
        "iaq": round(iaq, 0) if isinstance(iaq, (int, float)) else None,
        "rad_updated": radiation.get("updated"),
        "pressure": round(pressure, 1) if isinstance(pressure, (int, float)) else None,
        "trend_arrow": trend["arrow"] if trend else "…",
        "trend_text": trend["text"] if trend else "Збір даних…",
        "trend_delta": round(trend["delta"], 1) if trend else None,
        "trend_hours": trend["hours"] if trend else None,
        "trend_hint": trend["hint"] if trend else "",
        "server_time": time.strftime("%H:%M"),
    }
    body = json.dumps(out, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with _cache_lock:
        _notify_cache["ts"] = time.monotonic()
        _notify_cache["body"] = body
    return Response(body, mimetype="application/json; charset=utf-8", headers={"Cache-Control": "no-store"})


@app.route("/api/export.csv")
def api_export_csv():
    """Експорт історії вимірювань у CSV (з UTF-8 BOM для Excel)."""
    kind = request.args.get("type", "radiation")
    if kind not in ("radiation", "weather", "system"):
        if _is_funnel_request():
            ip = _client_ip()
            with _rl_lock:
                _funnel_stats["bad_req"] += 1
                _record_strike(ip, time.monotonic(), f"bad csv type={kind}")
        return Response("Bad Request", status=400)
    period = parse_period(request.args.get("period"))
    cache_key = (kind, period)
    now = time.monotonic()
    with _cache_lock:
        entry = _csv_cache.get(cache_key)
        if entry and now - entry[0] < 30.0:
            csv_data = entry[1]
        else:
            csv_data = None
    if csv_data is None:
        since = time.time() - period
        if kind == "weather":
            rows = [r for r in list(weather_history) if r.get("time", 0) >= since]
            cols = ["temperature", "humidity", "pressure", "iaq"]
        elif kind == "system":
            rows = [r for r in list(sys_history) if r.get("time", 0) >= since]
            cols = ["cpu_temp", "rx", "tx"]
        else:
            rows = [r for r in list(rad_history) if r.get("time", 0) >= since]
            cols = ["usvh", "avg3h", "cpm"]

        lines = ["time_iso," + ",".join(cols)]
        for r in rows:
            ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.get("time", 0)))
            vals = [("" if r.get(c) is None else str(r.get(c))) for c in cols]
            lines.append(ts + "," + ",".join(vals))
        csv_data = ("\ufeff" + "\n".join(lines) + "\n").encode("utf-8")
        with _cache_lock:
            _csv_cache[cache_key] = (time.monotonic(), csv_data)
    return Response(
        csv_data,
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="mesh_{kind}_{period}s.csv"'}
    )


@app.route("/static/<path:filename>")
def static_files(filename):
    safe_name = os.path.basename(filename)
    path = os.path.join("/home/example/mesh-monitor/static", safe_name)
    if not os.path.isfile(path):
        return ("Not found", 404)
    return send_file(path, mimetype="application/javascript")


@app.route("/MeshMonitor.apk")
def download_apk():
    return send_file(
        "/home/example/mesh-monitor/MeshMonitor.apk",
        mimetype="application/vnd.android.package-archive",
        as_attachment=True,
        download_name="MeshMonitor.apk"
    )


@app.route("/icon-192.png")
def icon_192():
    return send_file("/home/example/mesh-monitor/icon-192.png", mimetype="image/png")


@app.route("/icon-512.png")
def icon_512():
    return send_file("/home/example/mesh-monitor/icon-512.png", mimetype="image/png")


@app.route("/manifest.json")
def manifest_json():
    return jsonify({
        "name": "Mesh Monitor",
        "short_name": "MeshMonitor",
        "description": "Raspberry Pi Mesh & Radiation Monitor",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#070b10",
        "theme_color": "#070b10",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any maskable"}
        ]
    })


@app.route("/sw.js")
def service_worker():
    sw_code = (
        "self.addEventListener('install', e => self.skipWaiting());\n"
        "self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));\n"
        "self.addEventListener('fetch', e => {});\n"
    )
    return Response(sw_code, mimetype="application/javascript")


def format_tinygs_status():
    """Відповідь на команду /status у TinyGS Telegram-боті."""
    t = get_tinygs(force=True)
    if not t:
        return "🛰️ TinyGS не налаштовано (не вказано TINYGS_HOST)."
    with _tinygs_lock:
        crc_on = bool(tinygs_state.get("send_crc_err", True))
    crc_txt = "УВІМК (тихо)" if crc_on else "ВИМК (лише CRC OK)"

    if not t.get("online"):
        lines = [
            "🔴 Станція TinyGS зараз офлайн",
            f"Хост: {TINYGS_HOST}",
            f"Сповіщення CRC error (/crc): {crc_txt}",
        ]
        lp = t.get("last_pkt")
        if isinstance(lp, dict):
            lines.append(
                f"Останній пакет: {lp.get('sat', '—')} · {lp.get('date', '')} {lp.get('time', '')} "
                f"(SNR {lp.get('snr', '—')} дБ)"
            )
        return "\n".join(lines)

    wifi = t.get("wifi_rssi")
    wifi_txt = f"{int(round(wifi))} dBm" if isinstance(wifi, (int, float)) else "—"
    noise = t.get("noise")
    noise_txt = f"{noise:.1f} dBm" if isinstance(noise, (int, float)) else "—"
    el = t.get("el_deg")
    el_note = " (над горизонтом!)" if isinstance(el, (int, float)) and el > 0 else ""
    mod = t.get("mod") or "LoRa"
    mod_p = f"{mod} SF{t.get('p1', '—')} · CR{t.get('p2', '—')} · BW {t.get('bw', '—')} кГц" if mod.lower() == "lora" else f"{mod} · BW {t.get('bw', '—')} кГц"

    lines = [
        f"🛰️ Станція: {t.get('station', 'TinyGS')} (v{t.get('fw', '?')})",
        f"Статус: Онлайн · Радіо {t.get('radio', '—')} · MQTT {t.get('mqtt', '—')}",
        f"Wi-Fi: {wifi_txt} ({TINYGS_HOST})",
        f"Супутник: {t.get('sat', '—')}",
        f"Азимут / кут: {t.get('az_el', '—')}{el_note}",
        f"Модем: {t.get('freq', '433')} МГц · {mod_p}",
        f"Шум ефіру: {noise_txt}",
        f"Фільтр CRC error (/crc): {crc_txt}",
    ]
    lp = t.get("last_pkt")
    if isinstance(lp, dict):
        p_note = (lp.get("note") or "").strip()
        p_st = "⚠️ CRC err" if "crc" in p_note.lower() else "✅ CRC OK"
        lines.append(
            f"Останній пакет: {lp.get('sat', '—')} · {lp.get('date', '')} {lp.get('time', '')} "
            f"(SNR {lp.get('snr', '—')} дБ · {p_st})"
        )
    if TINYGS_STATION_URL:
        lines.append(f"🔗 {TINYGS_STATION_URL}")
    return "\n".join(lines)


def format_tinygs_today():
    """Відповідь на команду /today у TinyGS Telegram-боті."""
    now = time.time()
    lt = time.localtime(now)
    today_key = time.strftime("%Y-%m-%d", lt)
    since_24 = now - 86400
    with _tinygs_lock:
        d = dict(tinygs_daily.get(today_key) or {})
        tot_all = int(tinygs_state.get("packets_total") or 0)
        pkts_24 = [p for p in tinygs_packets if isinstance(p.get("time"), (int, float)) and p["time"] >= since_24]
        crc_on = bool(tinygs_state.get("send_crc_err", True))

    d_tot = int(d.get("total") or 0)
    d_ok = int(d.get("ok") or 0)
    d_crc = int(d.get("crc") or 0)

    t24 = len(pkts_24)
    ok24 = sum(1 for p in pkts_24 if p.get("crc_ok"))
    crc24 = t24 - ok24
    noise_vals = [
        r["tinygs_noise"] for r in list(sys_history)
        if r.get("time", 0) >= since_24 and isinstance(r.get("tinygs_noise"), (int, float))
    ]

    lines = [
        f"🛰️ TinyGS · Статистика на {time.strftime('%d.%m %H:%M', lt)}",
        _format_ok_line("Сьогодні з 00:00", d_tot, d_ok, d_crc),
        _format_ok_line("За останні 24 год", t24, ok24, crc24),
        f"Всього з моменту запуску: {tot_all}",
    ]
    best = d.get("best")
    if isinstance(best, dict) and isinstance(best.get("snr"), (int, float)):
        b_ok = "CRC OK" if best.get("crc_ok") else "CRC err"
        lines.append(
            f"Найкращий за сьогодні: {best.get('sat', '—')} (SNR {best['snr']:.2f} дБ · RSSI {best.get('rssi', '—')} dBm · {b_ok})"
        )
    sats = d.get("sats") or {}
    if sats:
        top_sats = ", ".join(f"{k} ({v})" for k, v in sorted(sats.items(), key=lambda x: -x[1])[:6])
        lines.append(f"Супутники сьогодні: {top_sats}")
    if noise_vals:
        lines.append(f"Шум ефіру 24 год: сер. {sum(noise_vals)/len(noise_vals):.1f} dBm (мін. {min(noise_vals):.1f} dBm)")
    lines.append(f"Фільтр CRC error (/crc): {'УВІМК' if crc_on else 'ВИМК'}")
    return "\n".join(lines)


def toggle_tinygs_crc_notify():
    """Перемикає сповіщення про пакети з CRC error в окремому боті."""
    with _tinygs_lock:
        cur = bool(tinygs_state.get("send_crc_err", True))
        nxt = not cur
        tinygs_state["send_crc_err"] = nxt
        save_json(TINYGS_STATE_FILE, tinygs_state)
    if nxt:
        return (
            "🔔 Сповіщення про пакети з CRC error УВІМКНЕНО (надходять без звуку).\n"
            "Вимкнути повторно: /crc"
        )
    return (
        "🔕 Сповіщення про пакети з CRC error ВИМКНЕНО — у Telegram надходитимуть лише чисті CRC OK.\n"
        "(У журнал подій і на графіки вони продовжують записуватись. Повернути: /crc)"
    )


def tinygs_bot_poller():
    """Інтерактивний прийом команд (/status, /today, /crc, /help) для окремого TinyGS-бота."""
    if not TINYGS_TG_BOT_TOKEN or TINYGS_TG_BOT_TOKEN == TG_BOT_TOKEN or not TG_CHAT_ID:
        return
    offset = 0
    try:
        skip_url = (
            f"https://api.telegram.org/bot{TINYGS_TG_BOT_TOKEN}/getUpdates"
            f"?offset=-1&limit=1&timeout=0&allowed_updates=%5B%22message%22%5D"
        )
        with urllib.request.urlopen(skip_url, timeout=10) as resp:
            init_data = json.loads(resp.read().decode("utf-8", "replace"))
        res0 = init_data.get("result") or []
        if res0:
            offset = int(res0[-1]["update_id"]) + 1
    except Exception as e:
        print(f"TinyGS bot init error: {e}", flush=True)

    help_text = (
        "🛰️ Команди бота TinyGS 433 МГц:\n"
        "/status — стан станції, поточний супутник, частота й шум ефіру\n"
        "/today — статистика за сьогодні та останні 24 год (% CRC OK)\n"
        "/crc — увімкнути або вимкнути сповіщення про CRC error\n"
        "/help — ця підказка"
    )

    while True:
        try:
            url = (
                f"https://api.telegram.org/bot{TINYGS_TG_BOT_TOKEN}/getUpdates"
                f"?offset={offset}&limit=10&timeout=25&allowed_updates=%5B%22message%22%5D"
            )
            with urllib.request.urlopen(url, timeout=35) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            if not data.get("ok"):
                time.sleep(5)
                continue
            for upd in data.get("result") or []:
                uid = int(upd.get("update_id") or 0)
                if uid >= offset:
                    offset = uid + 1
                msg = upd.get("message")
                if not isinstance(msg, dict):
                    continue
                cid = str((msg.get("chat") or {}).get("id") or "")
                if cid != str(TG_CHAT_ID):
                    continue
                text = (msg.get("text") or "").strip()
                if not text.startswith("/"):
                    continue
                cmd = text.split()[0].split("@")[0].lower()
                if cmd == "/status":
                    reply = format_tinygs_status()
                elif cmd == "/today":
                    reply = format_tinygs_today()
                elif cmd == "/crc":
                    reply = toggle_tinygs_crc_notify()
                elif cmd in ("/start", "/help"):
                    reply = help_text
                else:
                    continue
                send_telegram(reply, token=TINYGS_TG_BOT_TOKEN, silent=False)
        except Exception as e:
            print(f"TinyGS bot poll error: {e}", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    log_event("🚀 Сервер Mesh Monitor запущено", level="info", tg=False)
    threading.Thread(target=mqtt_worker, daemon=True).start()
    threading.Thread(target=sampler, daemon=True).start()
    threading.Thread(target=tinygs_bot_poller, daemon=True).start()
    app.run(host="0.0.0.0", port=8080, debug=False)
