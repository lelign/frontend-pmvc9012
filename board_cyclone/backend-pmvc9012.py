from flask import Flask, render_template, request, jsonify, send_from_directory, session, Response
from flask_sock import Sock
from PIL import Image, UnidentifiedImageError
import os
import subprocess
import json
# from datetime import datetime
from datetime import datetime, timedelta
from werkzeug.utils import secure_filename
import time
import ctypes
import shutil
import threading
import re
import ipaddress
import socket
import struct
import fcntl
from functools import wraps



_ACTIVE_CONVERSIONS = set()
_CONVERSION_LOCK = threading.Lock()

# Все поддерживаемые выходные форматы: "имя_формата": (ширина, высота)
# Ключ формата: (ширина_width, высота_height)
OUTPUT_FORMATS_MAP = {
    "1920x1080_p": (1920, 1080),
    "1920x1080_i": (1920, 1080),
    "1280x720_p":  (1280, 720),   
    "720x576_i":   (720, 576),
    "720x486_i":   (720, 486),
}


PICTURES_FOLDER = '/media/pictures'
DEFAULT_PICTURE = "pmvc9012.png"
# 250 МБ
MAX_PICTURES_BYTES = 250 * 1024 * 1024
# Предупреждение при заполнении
WARN_THRESHOLD_RATIO = 0.80


# Путь на энергонезависимом разделе SD-карты (сохраняется после reboot)
PRESET_FILE = '/etc/pmvc9012/preset.json'
DEFAULT_FILE = 'default.json'
# Дубликат в /tmp для совместимости с внешними скриптами/демонами
TMP_JSON_LOG = '/tmp/frontend_json'

# Поставьте True, пока в Quartus не разведены регистры матрицы (защита от зависания шины AXI).
# Когда регистры в Quartus будут готовы, переключите на False.
FPGA_SIMULATION_MODE = True

app = Flask(__name__, template_folder='templates')
sock = Sock(app)

FPGA_BRIDGE_BASE = 0xFF200000 
UPLOAD_FOLDER = '/tmp'

# Защита оперативной памяти платы от «декомпрессионных бомб» (макс. ~16 Мп, например 4096x4096)
Image.MAX_IMAGE_PIXELS = 16_777_216
ALLOWED_FORMATS = {'PNG', 'JPEG'}
LINK_422_PATH = '/media/pictures/link.422'  # Или '/tmp/link.422', если C++ демон читает из /tmp

'''
OUTPUT_REG_OFFSETS = {
    "PRG": 0, "В1": 4, "В2": 8, "В3": 12, "В4": 16,
    "В5": 20, "В6": 24, "В7": 28, "В8": 32, "В9": 36, "В10": 40
}
'''
'''
        const outputs = ["PRG1", "PRG2", "3", "4", "5", "6", "3GMon"];
        let activeConnections = { "PRG1": 1, "PRG2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "3GMon": 7 }; 
'''
OUTPUT_REG_OFFSETS = {
    "PRG1": 0, "PRG2": 4, "Out3": 8, "Out4": 12, "Out5": 16,
    "Out6": 20, "3GMon": 24
}

# Секретный ключ обязателен, если вы захотите проверять авторизацию через session
app.secret_key = 'your_super_secret_key_here'

# Временное хранилище текущего пароля (в продакшене используйте БД или файл конфигурации)
CURRENT_SYSTEM_PASSWORD = "admin"
# app = Flask(__name__)
# Путь к файлу конфигурации рядом со скриптом
CONFIG_FILE = os.path.join(os.path.dirname(__file__), 'system_config.json')
DEFAULT_PASSWORD = "profitt2023"

# Загружаем C-библиотеку для мгновенной упаковки 4:2:2
# _so_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pack422.so')
# if os.path.exists(_so_path):
#     try:
#         _PACK_LIB = ctypes.CDLL(_so_path)
#         _PACK_LIB.pack_ycbcr_to_422.argtypes = [
#             ctypes.c_char_p,
#             ctypes.c_char_p,
#             ctypes.c_size_t,
#             ctypes.c_int
#         ]
#         _PACK_LIB.pack_ycbcr_to_422.restype = None
#     except Exception as e:
#         print(f"[422 CACHE] Не удалось загрузить pack422.so: {e}", flush=True)
#         _PACK_LIB = None

# for interlasing
# _so_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pack422.so')
_PACK_LIB = None
_so_path = '/usr/bin/frontend-pmvc9012/pack422.so'
if os.path.exists(_so_path):
    try:
        # Загружаем напрямую в глобальную переменную
        lib = ctypes.CDLL(_so_path)
        lib.pack_ycbcr_to_422_v2.argtypes = [
            ctypes.c_char_p, # src
            ctypes.c_char_p, # dst
            ctypes.c_size_t, # width
            ctypes.c_size_t, # height
            ctypes.c_int,    # is_uyvy
            ctypes.c_int     # is_interlaced
        ]
        lib.pack_ycbcr_to_422_v2.restype = None
        
        # Фиксируем успешную загрузку в глобальной области
        _PACK_LIB = lib
        print("[422 CACHE] Глобальный флаг _PACK_LIB успешно переключен в True", flush=True)
    except Exception as e:
        print(f"[422 CACHE ERROR] Ошибка: {e}", flush=True)
        _PACK_LIB = None


# 1. Добавьте хранение активных WebSocket-клиентов и блокировку файла (чтобы C++ и Python не конфликтовали при чтении/записи):
_WS_CLIENTS = set()
_WS_LOCK = threading.Lock()
_LAST_PRESET_MTIME = 0.0
_IGNORE_NEXT_MTIME = False

def get_saved_password():
    """Читает измененный пароль из файла. Если файла нет, возвращает None."""
    if not os.path.exists(CONFIG_FILE):
        return None
    try:
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data.get("password")
    except Exception as e:
        print(f"[SYSTEM] Ошибка чтения файла конфигурации: {e}")
        return None


def save_new_password(new_pwd):
    """Сохраняет измененный пароль в файл."""
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump({"password": new_pwd}, f, indent=4)

# 1. Добавляем декоратор для проверки пароля
# def system_login_required(f):
#     @wraps(f)
#     def decorated(*args, **kwargs):
#         auth = request.authorization
#         # Проверяем введенный пользователем пароль с актуальным CURRENT_SYSTEM_PASSWORD
#         if not auth or auth.username != 'admin' or auth.password != CURRENT_SYSTEM_PASSWORD:
#             return Response(
#                 'Доступ ограничен. Введите актуальный пароль.', 401,
#                 {'WWW-Authenticate': 'Basic realm="System Dashboard"'}
#             )
#         return f(*args, **kwargs)
#     return decorated
def system_login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        auth = request.authorization
        saved_password = get_saved_password()  # Измененный пароль из файла
        
        # Проверяем, авторизован ли пользователь
        if auth and auth.username == 'admin':
            # Условие: пароль подходит, если он равен ИЛИ новому из файла, ИЛИ дефолтному
            if auth.password == saved_password or auth.password == DEFAULT_PASSWORD:
                return f(*args, **kwargs)
        
        # Если ни один пароль не подошел, требуем авторизацию
        return Response(
            'Доступ ограничен. Введите актуальный или дефолтный пароль.', 
            401,
            {'WWW-Authenticate': 'Basic realm="System Dashboard", charset="UTF-8"'}
        )
    return decorated



def get_active_format_name() -> str:
    """Возвращает текущее имя формата из пресета (по умолчанию '1920x1080_p')."""
    preset = load_preset()
    if preset and "inputs_settings" in preset:
        fmt = preset["inputs_settings"].get("output_format", "1920x1080_p")
        if fmt in OUTPUT_FORMATS_MAP:
            return fmt
    return "1920x1080_p"

def get_cache_path(image_path: str, fmt_name: str) -> str:
    """Формирует путь к .422 файлу для конкретного разрешения."""
    return f"{image_path}.{fmt_name}.422"

# def _build_single_422(img: Image.Image, cache_path: str, width: int, height: int, order: str = 'UYVY'):
#     """Конвертирует открытый объект Image в конкретный .422 файл (атомарно)."""
#     tmp_cache_path = cache_path + '.tmp'
#     ycbcr_bytes = img.resize((width, height)).convert('YCbCr').tobytes()

#     out = bytearray((width * height) * 2)
#     is_uyvy = 1 if order == 'UYVY' else 0

#     if _PACK_LIB is not None:
#         out_buf = (ctypes.c_char * len(out)).from_buffer(out)
#         _PACK_LIB.pack_ycbcr_to_422(ycbcr_bytes, out_buf, width * height, is_uyvy)
#     else:
#         y0, cb0, cr0 = ycbcr_bytes[0::6], ycbcr_bytes[1::6], ycbcr_bytes[2::6]
#         y1, cb1, cr1 = ycbcr_bytes[3::6], ycbcr_bytes[4::6], ycbcr_bytes[5::6]
#         cb = bytes((a + b) >> 1 for a, b in zip(cb0, cb1))
#         cr = bytes((a + b) >> 1 for a, b in zip(cr0, cr1))
#         if is_uyvy:
#             out[0::4], out[1::4], out[2::4], out[3::4] = cb, y0, cr, y1
#         else:
#             out[0::4], out[1::4], out[2::4], out[3::4] = cr, y0, cb, y1

#     with open(tmp_cache_path, 'wb') as f:
#         f.write(out)
#         f.flush()
#         os.fsync(f.fileno())
#     os.replace(tmp_cache_path, cache_path)

# for interlasing
def _build_single_422(img: Image.Image, cache_path: str, width: int, height: int, fmt_name: str, order: str = 'UYVY'):
    """Конвертирует открытый объект Image в конкретный .422 файл (атомарно)."""
    tmp_cache_path = cache_path + '.tmp'
    ycbcr_bytes = img.resize((width, height)).convert('YCbCr').tobytes()

    out = bytearray((width * height) * 2)
    is_uyvy = 1 if order == 'UYVY' else 0
    
    # Автоматически определяем interlaced-режим по суффиксу формата (например: "1920x1080_i")
    is_interlaced = 1 if fmt_name.endswith('_i') else 0

    if _PACK_LIB is not None:
        out_buf = (ctypes.c_char * len(out)).from_buffer(out)
        # Вызываем новую функцию с передачей геометрии и флага развертки
        _PACK_LIB.pack_ycbcr_to_422_v2(ycbcr_bytes, out_buf, width, height, is_uyvy, is_interlaced)
    else:
        # Запасной медленный вариант на чистом Python (если библиотека .so недоступна)
        # Разделяем исходный массив на строки для реализации interlacing
        print(f"bypass else _PACK_LIB is not None:", _PACK_LIB is not None)
        row_stride_src = width * 3
        row_stride_dst = width * 2
        half_height = height / 2

        for y in range(height):
            if is_interlaced:
                dst_y = (y // 2) if (y % 2 == 0) else (half_height + (y // 2))
            else:
                dst_y = y

            src_row = ycbcr_bytes[y * row_stride_src : (y + 1) * row_stride_src]
            row_out = bytearray(row_stride_dst)
            
            y0, cb0, cr0 = src_row[0::6], src_row[1::6], src_row[2::6]
            y1, cb1, cr1 = src_row[3::6], src_row[4::6], src_row[5::6]
            cb = bytes((a + b) >> 1 for a, b in zip(cb0, cb1))
            cr = bytes((a + b) >> 1 for a, b in zip(cr0, cr1))
            
            if is_uyvy:
                row_out[0::4], row_out[1::4], row_out[2::4], row_out[3::4] = cb, y0, cr, y1
            else:
                row_out[0::4], row_out[1::4], row_out[2::4], row_out[3::4] = cr, y0, cb, y1
                
            out[dst_y * row_stride_dst : (dst_y + 1) * row_stride_dst] = row_out

    with open(tmp_cache_path, 'wb') as f:
        f.write(out)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_cache_path, cache_path)


    
def _generate_all_422_worker(image_path: str, order: str, apply_after: bool):
    """Фоновый поток: конвертирует картинку сразу во ВСЕ 4 формата из OUTPUT_FORMATS_MAP."""
    t_start = time.perf_counter()
    active_fmt = get_active_format_name()

    try:
        # Открываем исходный PNG/JPEG один раз и генерируем все 4 кэша
        with Image.open(image_path) as base_img:
            # Сначала обрабатываем активный формат, чтобы сразу вывести его на HDMI без ожидания остальных
            ordered_formats = [active_fmt] + [k for k in OUTPUT_FORMATS_MAP if k != active_fmt]

            for fmt_name in ordered_formats:
                w, h = OUTPUT_FORMATS_MAP[fmt_name]
                c_path = get_cache_path(image_path, fmt_name)
                # _build_single_422(base_img, c_path, w, h, order)
                # for interlasing
                _build_single_422(base_img, c_path, w, h, fmt_name, order)

                # Как только готов активный формат — сразу отправляем его на HDMI
                if fmt_name == active_fmt and apply_after:
                    _write_422_to_hardware(c_path)

        total_ms = (time.perf_counter() - t_start) * 1000
        print(
            f"[422 ALL THREAD] '{os.path.basename(image_path)}': все 4 формата готовы за {total_ms:.1f} ms",
            flush=True
        )
    except Exception as e:
        print(f"[422 ALL ERROR] '{os.path.basename(image_path)}': {e}", flush=True)
    finally:
        with _CONVERSION_LOCK:
            _ACTIVE_CONVERSIONS.discard(image_path)

def generate_422_cache_async(image_path: str, order: str = 'UYVY', apply_after: bool = False):
    """Запускает фоновую генерацию всех 4 форматов .422."""
    with _CONVERSION_LOCK:
        if image_path in _ACTIVE_CONVERSIONS:
            return
        _ACTIVE_CONVERSIONS.add(image_path)

    t = threading.Thread(
        target=_generate_all_422_worker,
        args=(image_path, order, apply_after),
        daemon=True
    )
    t.start()

def _write_422_to_hardware(cache_path: str) -> str:
    """Обновляет символическую ссылку link.422 на активный .422 файл и выводит его в буфер."""
    # 1. Атомарно обновляем символическую ссылку link.422 -> cache_path
    tmp_link = LINK_422_PATH + '.tmp'
    if os.path.lexists(tmp_link):
        os.remove(tmp_link)
    os.symlink(cache_path, tmp_link)
    os.replace(tmp_link, LINK_422_PATH)

    # 2. Запись в аппаратный буфер (если требуется помимо симлинка)
    with open(cache_path, 'rb') as f:
        raw_422_data = f.read()

    target_dev = '/dev/fb0' if os.path.exists('/dev/fb0') else '/tmp/hdmi_output.422'
    with open(target_dev, 'wb') as out_dev:
        out_dev.write(raw_422_data)

    return f"выведено на {target_dev} ({len(raw_422_data)} байт), ссылка: {LINK_422_PATH}"


def render_image_to_hdmi(file_path: str) -> str:
    """Выводит готовый .422 файл для текущего формата или запускает фоновую конвертацию всех форматов."""
    fmt_name = get_active_format_name()
    cache_path = get_cache_path(file_path, fmt_name)

    if os.path.exists(cache_path):
        return _write_422_to_hardware(cache_path)

    generate_422_cache_async(file_path, apply_after=True)
    return f"запущена фоновая конвертация во все форматы (активный {fmt_name} выведется автоматически)"


def is_valid_image(file_storage) -> bool:
    """Проверяет бинарные заголовки и структуру файла, чтобы убедиться, что это реальный PNG или JPEG."""
    try:
        with Image.open(file_storage.stream) as img:
            if img.format not in ALLOWED_FORMATS:
                return False
            img.verify()
        
        # Возвращаем указатель потока в начало файла, чтобы сработал file.save()
        file_storage.stream.seek(0)
        return True
    except (UnidentifiedImageError, Exception):
        file_storage.stream.seek(0)
        return False

import ctypes

# Загружаем C-библиотеку для мгновенной упаковки 4:2:2
# _PACK_LIB = None
# _so_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pack422.so')
# if os.path.exists(_so_path):
#     try:
#         _PACK_LIB = ctypes.CDLL(_so_path)
#         _PACK_LIB.pack_ycbcr_to_422.argtypes = [
#             ctypes.c_char_p,
#             ctypes.c_char_p,
#             ctypes.c_size_t,
#             ctypes.c_int
#         ]
#         _PACK_LIB.pack_ycbcr_to_422.restype = None
#     except Exception as e:
#         print(f"[422 CACHE] Не удалось загрузить pack422.so: {e}", flush=True)
#         _PACK_LIB = None

# def generate_422_cache(image_path: str, width: int = 1920, height: int = 1080, order: str = 'VYUY') -> str:
# def generate_422_cache(image_path: str, width: int = 1920, height: int = 1080, order: str = 'UYVY') -> str:
#     t_start = time.perf_counter()
#     cache_path = image_path + '.422'
    
#     with Image.open(image_path) as img:
#         if img.size != (width, height):
#             img = img.resize((width, height), Image.Resampling.BILINEAR)
#         ycbcr_bytes = img.convert('YCbCr').tobytes()
        
#     t_pil = time.perf_counter()

#     out = bytearray((width * height) * 2)
#     '''
#     is_uyvy = 1 -> в C сработает ветка if (is_uyvy)
#     _PACK_LIB.pack_ycbcr_to_422(ycbcr_bytes, out_buf, width * height, 1)
#     is_uyvy = 0 -> в C сработает ветка else
#     _PACK_LIB.pack_ycbcr_to_422(ycbcr_bytes, out_buf, width * height, 0)
#     '''
#     is_uyvy = 1 if order == 'UYVY' else 0

#     if _PACK_LIB is not None:
#         # Быстрая упаковка на C + NEON (~5-8 мс)
#         out_buf = (ctypes.c_char * len(out)).from_buffer(out)
#         _PACK_LIB.pack_ycbcr_to_422(ycbcr_bytes, out_buf, width * height, is_uyvy)
#     else:
#         # Запасной вариант на срезах Python
#         y0, cb0, cr0 = ycbcr_bytes[0::6], ycbcr_bytes[1::6], ycbcr_bytes[2::6]
#         y1, cb1, cr1 = ycbcr_bytes[3::6], ycbcr_bytes[4::6], ycbcr_bytes[5::6]
#         cb = bytes((a + b) >> 1 for a, b in zip(cb0, cb1))
#         cr = bytes((a + b) >> 1 for a, b in zip(cr0, cr1))
#         if is_uyvy:
#             out[0::4], out[1::4], out[2::4], out[3::4] = cb, y0, cr, y1
#         else:
#             out[0::4], out[1::4], out[2::4], out[3::4] = cr, y0, cb, y1
#     t_pack = time.perf_counter()

#     with open(cache_path, 'wb') as f:
#         f.write(out)
#     t_end = time.perf_counter()

#     print(
#         f"[422 CACHE] '{os.path.basename(image_path)}' ({width}x{height}, {order}): "
#         f"total={(t_end - t_start)*1000:.1f} ms (Pillow={(t_pil - t_start)*1000:.1f} ms, "
#         f"Pack={(t_pack - t_pil)*1000:.1f} ms, Write={(t_end - t_pack)*1000:.1f} ms)",
#         flush=True
#     )
#     return cache_path




# Cb/Y0/Cr/Y1
# def generate_422_cache(image_path: str, width: int = 1920, height: int = 1080) -> str:
#     """Converts PNG/JPEG to 4:2:2 UYVY (Cb, Y0, Cr, Y1) once and saves a .422 cache file."""
#     cache_path = image_path + '.422'
    
#     # Pillow uses NEON-accelerated C code for decode, resize, and RGB->YCbCr
#     with Image.open(image_path) as img:
#         ycbcr_bytes = img.resize((width, height)).convert('YCbCr').tobytes()

#     # Pack 4:4:4 (6 bytes per 2 pixels) into 4:2:2 UYVY (4 bytes per 2 pixels)
#     out = bytearray((width * height) * 2)
#     j = 0
#     for i in range(0, len(ycbcr_bytes), 6):
#         out[j]     = (ycbcr_bytes[i + 1] + ycbcr_bytes[i + 4]) >> 1  # Cb
#         out[j + 1] = ycbcr_bytes[i]                                  # Y0
#         out[j + 2] = (ycbcr_bytes[i + 2] + ycbcr_bytes[i + 5]) >> 1  # Cr
#         out[j + 3] = ycbcr_bytes[i + 3]                              # Y1
#         j += 4

#     with open(cache_path, 'wb') as f:
#         f.write(out)
        
#     return cache_path

def get_folder_size(folder_path: str) -> int:
    """Подсчитывает общий размер всех файлов в папке в байтах."""
    total = 0
    if not os.path.exists(folder_path):
        return 0
    for entry in os.scandir(folder_path):
        if entry.is_file():
            total += entry.stat().st_size
    return total

def get_active_resolution() -> tuple[int, int]:
    """Читает выбранное разрешение из preset.json (по умолчанию 1920x1080)."""
    preset = load_preset()
    fmt = "1080x1920"
    if preset and "inputs_settings" in preset:
        fmt = preset["inputs_settings"].get("output_format", "1080x1920")
    
    # В строках формата первое число — высота (строки), второе — ширина (пиксели в строке)
    mapping = {
        "1080x1920": (1920, 1080),
        "720x1280":  (1280, 720),
        "576x720":   (720, 576),
        "486x720":   (720, 486),
    }
    # OUTPUT_FORMATS_MAP = {
    # "1920x1080_p": (1920, 1080),
    # "1920x1080_i": (1920, 1080),
    # "1280x720_p":  (1280, 720),   
    # "720x576_i":   (720, 576),
    # "720x486_i":   (720, 486),
    # }
    return mapping.get(fmt, (1920, 1080))

# def render_image_to_hdmi(file_path: str) -> str:
#     """Loads pre-cached .422 data (or generates it if missing) and writes to output buffer."""
#     cache_path = file_path + '.422'
#     if not os.path.exists(cache_path):
#         generate_422_cache_async(file_path)

#     with open(cache_path, 'rb') as f:
#         raw_422_data = f.read()

#     # Write to framebuffer or FPGA DMA buffer
#     target_dev = '/dev/fb0' if os.path.exists('/dev/fb0') else '/tmp/hdmi_output.422'
#     with open(target_dev, 'wb') as out_dev:
#         out_dev.write(raw_422_data)

#     return f"выведено на {target_dev} ({len(raw_422_data)} байт)"

def apply_matrix_to_hardware(connections: dict):
    """Записывает таблицу коммутации в регистры FPGA (с защитой от сбоя шины)."""
    fallback_lines = []
    for output_name, input_value in connections.items():
        if output_name in OUTPUT_REG_OFFSETS:
            reg_address = FPGA_BRIDGE_BASE + OUTPUT_REG_OFFSETS[output_name]
            val = int(input_value)
            try:
                if FPGA_SIMULATION_MODE or os.path.exists('/tmp/fpga_sim'):
                    raise RuntimeError("Simulation mode active")

                subprocess.run(
                    ["devmem2", hex(reg_address), "w", str(val)],
                    check=True,
                    timeout=0.5,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
            except Exception:
                fallback_lines.append(f"{output_name} ({hex(reg_address)}): {val}")

    if fallback_lines:
        with open('/tmp/frontend_message', 'w', encoding='utf-8') as f:
            f.write("\n".join(fallback_lines) + "\n")

    for output_name, input_value in connections.items():
        if output_name in OUTPUT_REG_OFFSETS:
            reg_address = FPGA_BRIDGE_BASE + OUTPUT_REG_OFFSETS[output_name]
            val = int(input_value)
            try:
                subprocess.run(
                    ["devmem2", hex(reg_address), "w", str(val)],
                    check=True,
                    timeout=0.5,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
            except Exception:
                fallback_lines.append(f"{output_name} ({hex(reg_address)}): {val}")

    if fallback_lines:
        with open('/tmp/frontend_message', 'w', encoding='utf-8') as f:
            f.write("\n".join(fallback_lines) + "\n")

# def save_preset(payload: dict):
#     """Сохраняет актуальный пресет на SD-карту (атомарно) и в /tmp."""
#     os.makedirs(os.path.dirname(PRESET_FILE), exist_ok=True)
#     tmp_file = PRESET_FILE + '.tmp'
    
#     # Атомарная запись защищает файл от повреждения при внезапном отключении питания
#     with open(tmp_file, 'w', encoding='utf-8') as f:
#         json.dump(payload, f, ensure_ascii=False, indent=2)
#         f.flush()
#         os.fsync(f.fileno())
#     os.replace(tmp_file, PRESET_FILE)

#     # Дописываем в лог-последовательность /tmp/frontend_json
#     with open(TMP_JSON_LOG, 'a', encoding='utf-8') as f:
#         f.write(json.dumps(payload, ensure_ascii=False) + "\n")

# Обновите функцию save_preset(payload), чтобы фоновый наблюдатель не реагировал на собственные сохранения Python:

_LAST_PRESET_TEXT = ""
_PRESET_IO_LOCK = threading.Lock()

def save_preset(payload: dict):
    """Атомарно сохраняет пресет на SD-карту и обновляет эталонный текст для наблюдателя."""
    global _LAST_PRESET_TEXT
    os.makedirs(os.path.dirname(PRESET_FILE), exist_ok=True)
    tmp_file = PRESET_FILE + '.tmp'
    
    serialized = json.dumps(payload, ensure_ascii=False, indent=2)

    # MAC
    sys_net = payload.setdefault("system_settings", {}).setdefault("network", {})
    sys_net["mac"] = get_eth0_mac('eth0')
    
    with _PRESET_IO_LOCK:
        with open(tmp_file, 'w', encoding='utf-8') as f:
            f.write(serialized)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, PRESET_FILE)
        _LAST_PRESET_TEXT = serialized

    with open(TMP_JSON_LOG, 'a', encoding='utf-8') as f:
        f.write(json.dumps(payload, ensure_ascii=False) + "\n")


'''
Добавьте фоновый поток _watch_preset_worker(), который каждые 0.5 секунды проверяет изменения от C++ приложения:
'''
def _broadcast_preset(preset_data: dict):
    """Отправляет актуальный пресет всем подключенным браузерам."""
    msg = json.dumps({
        "type": "load_preset",
        "preset": preset_data
    }, ensure_ascii=False)
    
    with _WS_LOCK:
        dead_clients = []
        for client in _WS_CLIENTS:
            try:
                client.send(msg)
            except Exception:
                dead_clients.append(client)
        for dc in dead_clients:
            _WS_CLIENTS.discard(dc)

def get_eth0_mac(ifname: str = 'eth0') -> str:
    """Читает реальный аппаратный MAC-адрес интерфейса из /sys/class/net."""
    mac_path = f'/sys/class/net/{ifname}/address'
    if os.path.exists(mac_path):
        try:
            with open(mac_path, 'r', encoding='utf-8') as f:
                mac = f.read().strip().upper()
                if mac:
                    return mac
        except Exception:
            pass
    return "00:00:00:00:00:00"

def get_uptime():
    try:
        with open('/proc/uptime', 'r') as f:
            uptime_seconds = float(f.readline().split()[0])            
        # Используем импортированный класс timedelta напрямую
        uptime_string = str(timedelta(seconds=int(uptime_seconds)))
        return uptime_string
    except Exception as e:
        return f"Ошибка получения аптайма: {e}"
    
def get_curr_time():    
    date_now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return date_now
    
def _watch_preset_worker():
    """Каждые 0.5 сек проверяет внешние изменения preset.json (от C++ или nano)."""
    global _LAST_PRESET_TEXT
    last_known_img = None

    if os.path.exists(PRESET_FILE):
        try:
            with open(PRESET_FILE, 'r', encoding='utf-8') as f:
                _LAST_PRESET_TEXT = f.read()
            init_data = json.loads(_LAST_PRESET_TEXT)
            last_known_img = init_data.get("inputs_settings", {}).get("active_hdmi_image")
        except Exception:
            pass

    while True:
        time.sleep(0.5)
        if not os.path.exists(PRESET_FILE):
            continue

        try:
            with _PRESET_IO_LOCK:
                with open(PRESET_FILE, 'r', encoding='utf-8') as f:
                    current_raw_text = f.read()

            if current_raw_text and current_raw_text != _LAST_PRESET_TEXT:
                new_preset = json.loads(current_raw_text)
                
                _LAST_PRESET_TEXT = current_raw_text
                print("[PRESET WATCHER] Внешнее изменение preset.json -> обновление UI", flush=True)

                new_img = new_preset.get("inputs_settings", {}).get("active_hdmi_image")
                if new_img and new_img != last_known_img:
                    last_known_img = new_img
                    img_path = os.path.join(PICTURES_FOLDER, new_img)
                    if os.path.exists(img_path):
                        render_image_to_hdmi(img_path)

                _broadcast_preset(new_preset)
        except json.JSONDecodeError:
            pass
        except Exception as e:
            print(f"[PRESET WATCHER ERROR] {e}", flush=True)


# Запускаем наблюдатель при старте сервера
threading.Thread(target=_watch_preset_worker, daemon=True).start()


# def load_preset() -> dict | None:
#     """Читает сохраненный пресет при загрузке платы или подключении клиента."""
#     if os.path.exists(PRESET_FILE):
#         try:
#             with open(PRESET_FILE, 'r', encoding='utf-8') as f:
#                 return json.load(f)
#         except Exception as e:
#             print(f"Ошибка чтения пресета: {e}")
#     else:
#         try:
#             with open(DEFAULT_FILE, 'r', encoding='utf-8') as f:
#                 return json.load(f)
#         except Exception as e:
#             print(f"Ошибка чтения file default: {e}")

#     return None

def load_preset() -> dict:
    """Загружает пресет с диска и динамически подставляет актуальные сетевые данные."""
    if not os.path.exists(PRESET_FILE):
        # return {}
        shutil.copy2(DEFAULT_FILE, PRESET_FILE)
        
    try:
        with open(PRESET_FILE, 'r', encoding='utf-8') as f:
            preset = json.loads(f.read())
            
        # На лету внедряем реальный IP, маску и шлюз, если активен DHCP
        sys_net = preset.setdefault("system_settings", {}).setdefault("network", {})
        
        # Получаем живые данные из ОС (используем вашу рабочую функцию get_net_info)
        real_net_info = get_net_info('eth0') 
        
        if sys_net.get("mode") == "dhcp":
            sys_net["ip_address"] = real_net_info.get("ip", "")
            sys_net["netmask"] = real_net_info.get("netmask", "")
            sys_net["gateway"] = real_net_info.get("gateway", "")
            
        # MAC-адрес всегда держим аппаратным и актуальным
        sys_net["mac"] = get_eth0_mac('eth0') 
        # add uptime & system_time
        diag = preset.setdefault("system_settings", {}).setdefault("diagnostics", {})
        diag["uptime"] = get_uptime()
        diag["system_time"] = get_curr_time()
        
        return preset
    except Exception:
        return {}

def get_net_info(ifname='eth0'):
    """Читает текущий IP, маску подсети, шлюз и MAC-адрес интерфейса."""
    info = {"ip": "", "netmask": "", "gateway": "", "mac": "00:00:00:00:00:00"}
    
    # 1. MAC-адрес
    mac_path = f'/sys/class/net/{ifname}/address'
    if os.path.exists(mac_path):
        try:
            with open(mac_path, 'r') as f:
                info["mac"] = f.read().strip().upper()
        except Exception:
            pass

    # 2. IP и Netmask через ioctl
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        packed_ifname = struct.pack('256s', ifname[:15].encode('utf-8'))
        # SIOCGIFADDR = 0x8915
        ip_raw = fcntl.ioctl(s.fileno(), 0x8915, packed_ifname)[20:24]
        info["ip"] = socket.inet_ntoa(ip_raw)
        # SIOCGIFNETMASK = 0x891b
        mask_raw = fcntl.ioctl(s.fileno(), 0x891b, packed_ifname)[20:24]
        info["netmask"] = socket.inet_ntoa(mask_raw)
    except Exception:
        pass

    # 3. Default Gateway из /proc/net/route
    try:
        with open('/proc/net/route', 'r') as f:
            for line in f.readlines()[1:]:
                parts = line.strip().split()
                if len(parts) >= 3 and parts[0] == ifname and parts[1] == '00000000':
                    gw_hex = int(parts[2], 16)
                    info["gateway"] = socket.inet_ntoa(struct.pack("<L", gw_hex))
                    break
    except Exception:
        pass

    return info

def update_preset_hdmi_image(filename: str | None):
    """Сохраняет имя активной картинки HDMI в /etc/pmvc9012/preset.json."""
    preset = load_preset() or {
        "type": "state_sync",
        "inputs_settings": {},
        "system_settings": {}
    }
    if "inputs_settings" not in preset:
        preset["inputs_settings"] = {}
        
    preset["inputs_settings"]["active_hdmi_image"] = filename
    preset["server_timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_preset(preset)

# WebSocket эндпоинт для контроля связи (Heartbeat)
@sock.route('/ws')
def websocket(ws):
    with _WS_LOCK:
        _WS_CLIENTS.add(ws)
    preset_sent = False

    try:
        while True:
            try:
                data = ws.receive()
            except Exception:
                break
                
            if data is None:
                break

            if data == 'ping':
                if not preset_sent:
                    preset_sent = True
                    current_preset = load_preset()
                    if current_preset:
                        # Отправляем ОДИН пакет вместо двух подряд
                        ws.send(json.dumps({
                            "type": "load_preset",
                            "preset": current_preset
                        }, ensure_ascii=False))
                        continue
                ws.send('pong')
                continue

            try:
                payload = json.loads(data)
                if isinstance(payload, dict) and payload.get("type") == "state_sync":
                    old_preset = load_preset() or {}
                    old_inputs = old_preset.get("inputs_settings", {})
                    new_inputs = payload.setdefault("inputs_settings", {})

                    # 1. Защищаем active_hdmi_image от случайного затирания пустым значением
                    if not new_inputs.get("active_hdmi_image") and old_inputs.get("active_hdmi_image"):
                        new_inputs["active_hdmi_image"] = old_inputs["active_hdmi_image"]

                    old_fmt = old_inputs.get("output_format")
                    new_fmt = new_inputs.get("output_format")

                    payload["server_timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    save_preset(payload)
                    
                    # 2. Применяем коммутацию матрицы
                    matrix_conn = new_inputs.get("matrix_connections", {})
                    apply_matrix_to_hardware(matrix_conn)

                    # 3. Перевыводим картинку на HDMI только если изменился Output Format
                    active_img = new_inputs.get("active_hdmi_image")
                    if active_img and new_fmt != old_fmt:
                        img_path = os.path.join(PICTURES_FOLDER, active_img)
                        if os.path.exists(img_path):
                            render_image_to_hdmi(img_path)

                    ws.send(json.dumps({"type": "ack", "status": "saved"}))
            except Exception as e:
                ws.send(json.dumps({"type": "error", "message": str(e)}))
    finally:
        with _WS_LOCK:
            _WS_CLIENTS.discard(ws)

@app.route('/api/system/password', methods=['POST'])
@system_login_required  # <-- Чтобы менять пароль мог только тот, кто уже вошел
def change_system_password():
    # 1. Получаем JSON-данные из тела запроса fetch()
    data = request.get_json()
    
    # Защита от пустых запросов или некорректного JSON
    if not data or 'password' not in data:
        return jsonify({"status": "error", "message": "Пароль не передан"}), 400
    
    new_password = data['password'].strip()
    
    # 2. Дополнительная проверка на стороне сервера (безопасность)
    if not new_password:
        return jsonify({"status": "error", "message": "Пароль не может быть пустым"}), 400
        
    if len(new_password) < 4:  # Пример вашей кастомной валидации
        return jsonify({"status": "error", "message": "Пароль слишком короткий"}), 400

    # 3. Сохраняем новый пароль
    global CURRENT_SYSTEM_PASSWORD
    CURRENT_SYSTEM_PASSWORD = new_password
    
    # Опционально: если вы используете сессии для авторизации в админке, 
    # можно обновить статус пользователя, чтобы ему не пришлось заново логиниться
    # session['admin_password'] = new_password 

    print(f"[SYSTEM] Пароль успешно изменен на: {CURRENT_SYSTEM_PASSWORD}") # Для логов в консоли
    
    # 4. Возвращаем успешный ответ со статусом 200 OK
    return jsonify({"status": "success", "message": "Пароль изменен"}), 200


@app.route('/')
@system_login_required  # <-- ТЕПЕРЬ СЮДА НЕЗАЛОГИНЕННЫМ НЕЗАЙТИ
def index():
    return render_template('index.html')

@app.route('/api/matrix/apply', methods=['POST'])
def apply_matrix():
    data = request.get_json()
    if not data: 
        return jsonify({"status": "error", "message": "No data"}), 400
    
    fallback_lines = []

    for output_name, input_value in data.items():
        if output_name in OUTPUT_REG_OFFSETS:
            reg_address = FPGA_BRIDGE_BASE + OUTPUT_REG_OFFSETS[output_name]
            val = int(input_value)
            
            try:
                if FPGA_SIMULATION_MODE or os.path.exists('/tmp/fpga_sim'):
                    raise RuntimeError("Simulation mode active")
                
                subprocess.run(
                    ["devmem2", hex(reg_address), "w", str(val)],
                    check=True,
                    timeout=0.5,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
            except Exception as e:
                fallback_lines.append(f"{output_name} ({hex(reg_address)}): {val}")

    if fallback_lines:
        with open('/tmp/frontend_message', 'w', encoding='utf-8') as f:
            f.write("\n".join(fallback_lines) + "\n")
            
    return jsonify({"status": "success"})

@app.route('/media/pictures/<path:filename>')
def serve_picture(filename):
    safe_name = os.path.basename(filename)
    return send_from_directory(PICTURES_FOLDER, safe_name)

# 1. Получить список всех файлов в /media/pictures и текущий размер папки
@app.route('/api/hdmi/list', methods=['GET'])
def list_images():
    os.makedirs(PICTURES_FOLDER, exist_ok=True)
    
    def scan_pictures():
        result = []
        for entry in os.scandir(PICTURES_FOLDER):
            if entry.is_file() and entry.name.lower().endswith(('.png', '.jpg', '.jpeg')):
                result.append({
                    "name": entry.name,
                    "size_kb": round(entry.stat().st_size / 1024, 1)
                })
        result.sort(key=lambda x: x["name"].lower())
        return result

    files = scan_pictures()

    # Если папка пуста и задан файл по умолчанию — копируем его и обновляем список
    if not files and os.path.exists(DEFAULT_PICTURE):
        dest_path = os.path.join(PICTURES_FOLDER, os.path.basename(DEFAULT_PICTURE))
        shutil.copy2(DEFAULT_PICTURE, dest_path)
        generate_422_cache_async(dest_path)
        files = scan_pictures()
    
    used_bytes = get_folder_size(PICTURES_FOLDER)
    used_mb = round(used_bytes / (1024 * 1024), 1)
    is_warning = used_bytes >= (MAX_PICTURES_BYTES * WARN_THRESHOLD_RATIO)
    
    return jsonify({
        "files": files,
        "used_mb": used_mb,
        "max_mb": 250,
        "warning": is_warning
    })

# 2. Выбрать уже существующий файл из /media/pictures и вывести на HDMI
@app.route('/api/hdmi/select', methods=['POST'])
def select_image():
    data = request.get_json()
    if not data or 'filename' not in data:
        return jsonify({"error": "Имя файла не указано"}), 400
        
    filename = secure_filename(data['filename'])
    file_path = os.path.join(PICTURES_FOLDER, filename)
    
    if not os.path.exists(file_path):
        return jsonify({"error": f"Файл '{filename}' не найден"}), 404
        
    try:
        fb_msg = render_image_to_hdmi(file_path)

        update_preset_hdmi_image(filename)

        return jsonify({
            "status": "success",
            "message": f"Выбран файл '{filename}': {fb_msg}."
        })
    except Exception as e:
        return jsonify({"error": f"Ошибка вывода изображения: {str(e)}"}), 500

# 3. Удалить файл из /media/pictures (для освобождения места)
@app.route('/api/hdmi/delete', methods=['POST'])
def delete_image():
    data = request.get_json()
    if not data or 'filename' not in data:
        return jsonify({"error": "Имя файла не указано"}), 400
        
    filename = secure_filename(data['filename'])
    if not filename:
        return jsonify({"error": "Некорректное имя файла"}), 400

    file_path = os.path.join(PICTURES_FOLDER, filename)
    
    if not os.path.exists(file_path):
        return jsonify({"error": "Файл не найден"}), 404

    # Защита от удаления файла, который прямо сейчас конвертируется в фоновом потоке
    with _CONVERSION_LOCK:
        if file_path in _ACTIVE_CONVERSIONS:
            return jsonify({"error": "Файл сейчас конвертируется, подождите пару секунд"}), 409

    try:
        # 1. Удаляем исходный файл
        os.remove(file_path)

        # 2. Удаляем все 4 кэша форматов (обратите внимание на отступ внутри цикла!)
        for fmt_name in OUTPUT_FORMATS_MAP:
            c_path = get_cache_path(file_path, fmt_name)
            if os.path.exists(c_path):
                os.remove(c_path)

        # На случай, если остался старый одиночный .422 файл без имени формата
        if os.path.exists(file_path + '.422'):
            os.remove(file_path + '.422')
        
        # 3. Обновляем пресет на SD-карте после реального удаления файла
        # Если удалили активную картинку — переключаем пресет и link.422 на DEFAULT_PICTURE
        current = load_preset()
        if current and current.get("inputs_settings", {}).get("active_hdmi_image") == filename:
            default_name = os.path.basename(DEFAULT_PICTURE)
            default_dest = os.path.join(PICTURES_FOLDER, default_name)
            
            # Если файла по умолчанию вдруг нет в /media/pictures — копируем DEFAULT_PICTURE
            if not os.path.exists(default_dest) and os.path.exists(DEFAULT_PICTURE):
                shutil.copy2(DEFAULT_PICTURE, default_dest)
                
            if os.path.exists(default_dest):
                update_preset_hdmi_image(default_name)
                render_image_to_hdmi(default_dest)
            else:
                update_preset_hdmi_image(None)
            
        return jsonify({"status": "success", "message": f"Файл '{filename}' и его кэши удалены."})
    except Exception as e:
        return jsonify({"error": f"Ошибка удаления файла: {str(e)}"}), 500

@app.route('/api/hdmi/upload', methods=['POST'])
def upload_image():
    if 'file' not in request.files:
        return jsonify({"error": "Файл не передан"}), 400
        
    file = request.files['file']
    if file.filename == '':
        return jsonify({"error": "Имя файла пустое"}), 400

    if not is_valid_image(file):
        return jsonify({
            "status": "error",
            "error": "Неверный формат файла. Разрешены только PNG и JPEG."
        }), 400

    os.makedirs(PICTURES_FOLDER, exist_ok=True)
    filename = secure_filename(file.filename)
    if not filename:
        filename = f"image_{int(datetime.now().timestamp())}.png"
        
    file_path = os.path.join(PICTURES_FOLDER, filename)

    # Защита от перезаписи файла, который прямо сейчас обрабатывается в фоне
    with _CONVERSION_LOCK:
        if file_path in _ACTIVE_CONVERSIONS:
            return jsonify({"error": "Этот файл сейчас конвертируется, подождите пару секунд"}), 409

    # Узнаем размер загружаемого файла
    file.seek(0, os.SEEK_END)
    new_file_size = file.tell()
    file.seek(0)

    # Суммарный размер всех 4 будущих .422 кэшей (~7.53 МБ)
    expected_cache_size = sum(w * h * 2 for w, h in OUTPUT_FORMATS_MAP.values())

    # Вычитаем размер старого файла и его старых кэшей (если перезаписываем существующий файл)
    current_size = get_folder_size(PICTURES_FOLDER)
    if os.path.exists(file_path):
        current_size -= os.path.getsize(file_path)
    for fmt_name in OUTPUT_FORMATS_MAP:
        old_c = get_cache_path(file_path, fmt_name)
        if os.path.exists(old_c):
            current_size -= os.path.getsize(old_c)

    projected_size = current_size + new_file_size + expected_cache_size

    if projected_size > MAX_PICTURES_BYTES:
        used_mb = round(current_size / (1024 * 1024), 1)
        return jsonify({
            "status": "error",
            "warning": True,
            "error": f"Превышен лимит 250 МБ! Занято {used_mb} МБ. Освободите место."
        }), 413

    # Удаляем старые .422 кэши перед сохранением нового файла, чтобы гарантированно запустился пересчет
    for fmt_name in OUTPUT_FORMATS_MAP:
        old_c = get_cache_path(file_path, fmt_name)
        if os.path.exists(old_c):
            os.remove(old_c)

    # 1. Сохраняем исходный PNG/JPEG
    file.save(file_path)
    
    # 2. Запускаем фоновую конвертацию во все 4 формата и автовывод активного
    fb_msg = render_image_to_hdmi(file_path)
    update_preset_hdmi_image(filename)

    used_mb = round(projected_size / (1024 * 1024), 1)
    usage_percent = round((projected_size / MAX_PICTURES_BYTES) * 100, 1)
    is_warning = projected_size >= (MAX_PICTURES_BYTES * WARN_THRESHOLD_RATIO)

    msg = f"Файл '{filename}' загружен: {fb_msg}. Занято: ~{used_mb} / 250 МБ."
    if is_warning:
        msg = f"ВНИМАНИЕ: Хранилище заполнено на {usage_percent}% ({used_mb} / 250 МБ)! " + msg

    return jsonify({
        "status": "success",
        "warning": is_warning,
        "used_mb": used_mb,
        "max_mb": 250,
        "message": msg
    })

@app.route('/api/system/network', methods=['POST'])
def set_system_network():
    data = request.get_json()
    if not data:
        return jsonify({"error": "Данные не переданы"}), 400

    mode = (data.get('mode') or 'static').strip().lower()
    ip_str = (data.get('ip') or data.get('ip_address') or '').strip()
    mask_str = (data.get('netmask') or '').strip()
    gw_str = (data.get('gateway') or '').strip()

    if mode == 'dhcp':
        new_eth0_str = "auto eth0\niface eth0 inet dhcp\n"
        apply_cmd = "sleep 1 && killall -q udhcpc || true; ip link set eth0 up && ip addr flush dev eth0 && udhcpc -i eth0 -b -p /var/run/udhcpc.eth0.pid"
        success_msg = "Режим DHCP применен и сохранен на SD-карту."
    else:
        try:
            ipaddress.IPv4Address(ip_str)
            cidr = ipaddress.IPv4Network(f"0.0.0.0/{mask_str}").prefixlen
            if gw_str:
                ipaddress.IPv4Address(gw_str)
        except Exception as e:
            return jsonify({"error": f"Неверный формат ({ip_str} / {mask_str} / {gw_str}): {str(e)}"}), 400

        new_eth0_block = [
            "auto eth0",
            "iface eth0 inet static",
            f"\taddress {ip_str}",
            f"\tnetmask {mask_str}",
        ]
        if gw_str:
            new_eth0_block.append(f"\tgateway {gw_str}")
        new_eth0_str = "\n".join(new_eth0_block) + "\n"

        # Надежное применение через iproute2 без риска оставить eth0 в состоянии DOWN
        apply_cmd = (
            f"sleep 1 && killall -q udhcpc || true; "
            f"ip link set eth0 up && ip addr flush dev eth0 && "
            f"ip addr add {ip_str}/{cidr} dev eth0"
        )
        if gw_str:
            apply_cmd += f" && ip route replace default via {gw_str} dev eth0"

        success_msg = f"Статический IP {ip_str}/{cidr} применен и сохранен."

    interfaces_path = '/etc/network/interfaces'
    try:
        with open(interfaces_path, 'r', encoding='utf-8') as f:
            content = f.read()

        pattern = re.compile(
            r'(?:^auto\s+eth0\s*\n)?^iface\s+eth0\s+inet\s+\w+.*?(?=\n(?:auto|iface|allow-|mapping|#|$)|\Z)',
            re.MULTILINE | re.DOTALL
        )
        if pattern.search(content):
            updated_content = pattern.sub(new_eth0_str.strip(), content, count=1)
        else:
            updated_content = content.rstrip() + "\n\n" + new_eth0_str

        tmp_path = interfaces_path + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as f:
            f.write(updated_content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, interfaces_path)
        
        # Гарантированно сбрасываем кэш файловой системы на SD-карту
        os.sync()

        # Запускаем применение в полностью отвязанной сессии (start_new_session=True)
        subprocess.Popen(["sh", "-c", apply_cmd], start_new_session=True)

        return jsonify({
            "status": "success",
            "message": success_msg
        })

    except Exception as e:
        return jsonify({"error": f"Ошибка записи /etc/network/interfaces: {str(e)}"}), 500


@app.route('/api/system/reboot', methods=['POST'])
def api_system_reboot():
    try:
        os.sync()
        subprocess.Popen(["sh", "-c", "sync && sleep 1 && reboot"], start_new_session=True)
        return jsonify({
            "status": "success",
            "message": "Устройство перезагружается. Ожидайте восстановления связи..."
        })
    except Exception as e:
        return jsonify({"error": f"Ошибка перезагрузки: {str(e)}"}), 500
    

saved_boot_preset = load_preset()
if saved_boot_preset and "inputs_settings" in saved_boot_preset:
    # 1. Восстановление коммутации матрицы
    matrix_conn = saved_boot_preset["inputs_settings"].get("matrix_connections", {})
    if matrix_conn:
        apply_matrix_to_hardware(matrix_conn)
        
    # 2. Восстановление заставки HDMI (/dev/fb0)
    active_img = saved_boot_preset["inputs_settings"].get("active_hdmi_image")
    if active_img:
        img_path = os.path.join(PICTURES_FOLDER, active_img)
        if os.path.exists(img_path):
            try:
                render_image_to_hdmi(img_path)
                print(f"[BOOT] Восстановлена заставка HDMI: {active_img}")
            except Exception as e:
                print(f"[BOOT] Ошибка вывода заставки {active_img}: {e}")

boot_preset = load_preset()
if boot_preset:
    real_mac = get_eth0_mac('eth0')
    net_sec = boot_preset.setdefault("system_settings", {}).setdefault("network", {})
    if net_sec.get("mac") != real_mac:
        net_sec["mac"] = real_mac
        save_preset(boot_preset)

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=80, debug=False)
#    app.run(host='0.0.0.0', port=5000, debug=False)

'''
ffplay -f rawvideo -video_size 1024x768 -pixel_format uyvy422 -vf swapuv 1000001444.jpg.422   < change colors u<>v
ffplay -f rawvideo -video_size 1024x768 -pixel_format uyvy422 1000001444.jpg.422              < not correct colors
ffprobe -f rawvideo -video_size 1024x768 -pixel_format uyvy422 1000001444.jpg.422
ffplay -f rawvideo -video_size 1920x1080 -pixel_format uyvy422 1000000822.jpg.422             < not correct colors
ffplay -f rawvideo -video_size 1920x1080 -pixel_format uyvy422 -vf swapuv 1000000822.jpg.422  < change colors u<>v

'''

'''
[422 CACHE] 'Screenshot_from_2026-11-12_21-54-35.png' 
(1920x1080, VYUY): total=16234.9 ms 
(Pillow=833.2 ms, < декодирование, ресайз до FullHD и перевод в YCbCr
Pack=15377.8 ms, < !!! цикл из 1 036 800 итераций 
Write=23.8 ms) < запись 4 МБ на SD-карту

# it's work too slow
def generate_422_cache(image_path: str, width: int = 1920, height: int = 1080, order: str = 'UYVY') -> str:
    """
    Converts PNG/JPEG to 4:2:2 once, saves a .422 cache file, and prints elapsed time.
    order='UYVY' -> Cb, Y0, Cr, Y1
    order='VYUY' -> Cr, Y0, Cb, Y1
    """
    order='VYUY' #-> Cr, Y0, Cb, Y1
    t_start = time.perf_counter()
    cache_path = image_path + '.422'
    
    # 1. Декодирование, ресайз и перевод в YCbCr (NEON)
    with Image.open(image_path) as img:
        ycbcr_bytes = img.resize((width, height)).convert('YCbCr').tobytes()
    t_pil = time.perf_counter()

    # 2. Упаковка в 4:2:2
    out = bytearray((width * height) * 2)
    j = 0

    if order == 'UYVY':
        # Cb, Y0, Cr, Y1
        for i in range(0, len(ycbcr_bytes), 6):
            out[j]     = (ycbcr_bytes[i + 1] + ycbcr_bytes[i + 4]) >> 1  # Cb
            out[j + 1] = ycbcr_bytes[i]                                  # Y0
            out[j + 2] = (ycbcr_bytes[i + 2] + ycbcr_bytes[i + 5]) >> 1  # Cr
            out[j + 3] = ycbcr_bytes[i + 3]                              # Y1
            j += 4
    else:
        # Cr, Y0, Cb, Y1 (VYUY)
        for i in range(0, len(ycbcr_bytes), 6):
            out[j]     = (ycbcr_bytes[i + 2] + ycbcr_bytes[i + 5]) >> 1  # Cr
            out[j + 1] = ycbcr_bytes[i]                                  # Y0
            out[j + 2] = (ycbcr_bytes[i + 1] + ycbcr_bytes[i + 4]) >> 1  # Cb
            out[j + 3] = ycbcr_bytes[i + 3]                              # Y1
            j += 4
    t_pack = time.perf_counter()

    # 3. Запись готового кэша на SD-карту
    with open(cache_path, 'wb') as f:
        f.write(out)
    t_end = time.perf_counter()

    # Вывод замера времени в консоль (flush=True чтобы сразу видеть в journalctl)
    pil_ms = (t_pil - t_start) * 1000
    pack_ms = (t_pack - t_pil) * 1000
    disk_ms = (t_end - t_pack) * 1000
    total_ms = (t_end - t_start) * 1000

    print(
        f"[422 CACHE] '{os.path.basename(image_path)}' ({width}x{height}, {order}): "
        f"total={total_ms:.1f} ms (Pillow={pil_ms:.1f} ms, Pack={pack_ms:.1f} ms, Write={disk_ms:.1f} ms)",
        flush=True
    )
        
    return cache_path



'''


'''
[422 CACHE] 'Screenshot_from_2026-10-19_15-17-22.png' 
(1920x1080, VYUY): 
total=1060.4 ms 
(Pillow=995.5 ms, 
Pack=40.7 ms, 
Write=24.2 ms)
'''


'''
ffmpeg -f lavfi -i "testsrc2=size=1920x1080:rate=1" \
  -vf "drawbox=x=(w-760)/2:y=(h-200)/2:w=760:h=200:color=black@0.75:t=fill, \
       drawtext=text='PMVC-9012':fontcolor=white:fontsize=96:x=(w-text_w)/2:y=(h-text_h)/2" \
  -frames:v 1 pmvc9012_testcard.png
  '''
