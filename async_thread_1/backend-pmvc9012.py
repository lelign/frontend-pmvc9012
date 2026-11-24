from flask import Flask, render_template, request, jsonify, send_from_directory
from flask_sock import Sock
from PIL import Image, UnidentifiedImageError
import os
import subprocess
import json
from datetime import datetime
from werkzeug.utils import secure_filename
import time
import ctypes
import shutil
import threading


_ACTIVE_CONVERSIONS = set()
_CONVERSION_LOCK = threading.Lock()


PICTURES_FOLDER = '/media/pictures'
DEFAULT_PICTURE = "pmvc9012.png"
# 250 МБ
MAX_PICTURES_BYTES = 250 * 1024 * 1024
# Предупреждение при заполнении
WARN_THRESHOLD_RATIO = 0.80


# Путь на энергонезависимом разделе SD-карты (сохраняется после reboot)
PRESET_FILE = '/etc/pmvc9012/preset.json'
DEFAULT_FILE = '/etc/pmvc9012/default.json'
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



# Загружаем C-библиотеку для мгновенной упаковки 4:2:2
_so_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pack422.so')
if os.path.exists(_so_path):
    try:
        _PACK_LIB = ctypes.CDLL(_so_path)
        _PACK_LIB.pack_ycbcr_to_422.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_size_t,
            ctypes.c_int
        ]
        _PACK_LIB.pack_ycbcr_to_422.restype = None
    except Exception as e:
        print(f"[422 CACHE] Не удалось загрузить pack422.so: {e}", flush=True)
        _PACK_LIB = None

def _generate_422_worker(image_path: str, width: int, height: int, order: str, apply_after: bool):
    """Background worker that builds the .422 cache atomically and optionally outputs to HDMI."""
    cache_path = image_path + '.422'
    tmp_cache_path = cache_path + '.tmp'
    t_start = time.perf_counter()

    try:
        with Image.open(image_path) as img:
            ycbcr_bytes = img.resize((width, height)).convert('YCbCr').tobytes()
        t_pil = time.perf_counter()

        out = bytearray((width * height) * 2)
        is_uyvy = 1 if order == 'UYVY' else 0

        if _PACK_LIB is not None:
            out_buf = (ctypes.c_char * len(out)).from_buffer(out)
            _PACK_LIB.pack_ycbcr_to_422(ycbcr_bytes, out_buf, width * height, is_uyvy)
        else:
            y0, cb0, cr0 = ycbcr_bytes[0::6], ycbcr_bytes[1::6], ycbcr_bytes[2::6]
            y1, cb1, cr1 = ycbcr_bytes[3::6], ycbcr_bytes[4::6], ycbcr_bytes[5::6]
            cb = bytes((a + b) >> 1 for a, b in zip(cb0, cb1))
            cr = bytes((a + b) >> 1 for a, b in zip(cr0, cr1))
            if is_uyvy:
                out[0::4], out[1::4], out[2::4], out[3::4] = cb, y0, cr, y1
            else:
                out[0::4], out[1::4], out[2::4], out[3::4] = cr, y0, cb, y1
        t_pack = time.perf_counter()

        # Write atomically so no reader sees a partial file
        with open(tmp_cache_path, 'wb') as f:
            f.write(out)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_cache_path, cache_path)
        t_end = time.perf_counter()

        print(
            f"[422 THREAD] '{os.path.basename(image_path)}' ({width}x{height}, {order}): "
            f"total={(t_end - t_start)*1000:.1f} ms (Pillow={(t_pil - t_start)*1000:.1f} ms, "
            f"Pack={(t_pack - t_pil)*1000:.1f} ms, Write={(t_end - t_pack)*1000:.1f} ms)",
            flush=True
        )

        # If requested (e.g., right after upload or select), push to output buffer now
        if apply_after:
            _write_422_to_hardware(cache_path)

    except Exception as e:
        print(f"[422 THREAD ERROR] '{os.path.basename(image_path)}': {e}", flush=True)
        if os.path.exists(tmp_cache_path):
            try:
                os.remove(tmp_cache_path)
            except OSError:
                pass
    finally:
        with _CONVERSION_LOCK:
            _ACTIVE_CONVERSIONS.discard(image_path)

def generate_422_cache_async(image_path: str, width: int = 1920, height: int = 1080, order: str = 'UYVY', apply_after: bool = False) -> str:
    """Starts background conversion thread if not already running for this file."""
    cache_path = image_path + '.422'
    with _CONVERSION_LOCK:
        if image_path in _ACTIVE_CONVERSIONS:
            return cache_path
        _ACTIVE_CONVERSIONS.add(image_path)

    t = threading.Thread(
        target=_generate_422_worker,
        args=(image_path, width, height, order, apply_after),
        daemon=True
    )
    t.start()
    return cache_path

def _write_422_to_hardware(cache_path: str) -> str:
    """Writes an existing .422 file to the hardware buffer."""
    with open(cache_path, 'rb') as f:
        raw_422_data = f.read()

    target_dev = '/dev/fb0' if os.path.exists('/dev/fb0') else '/tmp/hdmi_output.422'
    with open(target_dev, 'wb') as out_dev:
        out_dev.write(raw_422_data)

    return f"выведено на {target_dev} ({len(raw_422_data)} байт)"

def render_image_to_hdmi(file_path: str) -> str:
    """Outputs cached .422 immediately, or triggers background thread with auto-apply."""
    cache_path = file_path + '.422'
    if os.path.exists(cache_path):
        return _write_422_to_hardware(cache_path)

    # Cache not ready yet: start async conversion and apply automatically once done
    generate_422_cache_async(file_path, apply_after=True)
    return "запущена фоновая конвертация 4:2:2 (вывод на HDMI выполнится автоматически)"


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
_PACK_LIB = None
_so_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pack422.so')
if os.path.exists(_so_path):
    try:
        _PACK_LIB = ctypes.CDLL(_so_path)
        _PACK_LIB.pack_ycbcr_to_422.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_size_t,
            ctypes.c_int
        ]
        _PACK_LIB.pack_ycbcr_to_422.restype = None
    except Exception as e:
        print(f"[422 CACHE] Не удалось загрузить pack422.so: {e}", flush=True)
        _PACK_LIB = None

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
        "720x1200":  (1200, 720),
        "625x720":   (720, 625),
        "525x720":   (720, 525),
    }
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

def save_preset(payload: dict):
    """Сохраняет актуальный пресет на SD-карту (атомарно) и в /tmp."""
    os.makedirs(os.path.dirname(PRESET_FILE), exist_ok=True)
    tmp_file = PRESET_FILE + '.tmp'
    
    # Атомарная запись защищает файл от повреждения при внезапном отключении питания
    with open(tmp_file, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_file, PRESET_FILE)

    # Дописываем в лог-последовательность /tmp/frontend_json
    with open(TMP_JSON_LOG, 'a', encoding='utf-8') as f:
        f.write(json.dumps(payload, ensure_ascii=False) + "\n")

def load_preset() -> dict | None:
    """Читает сохраненный пресет при загрузке платы или подключении клиента."""
    if os.path.exists(PRESET_FILE):
        try:
            with open(PRESET_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"Ошибка чтения пресета: {e}")
    else:
        try:
            with open(DEFAULT_FILE, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            print(f"Ошибка чтения file default: {e}")

    return None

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
    preset_sent = False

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
                payload["server_timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                save_preset(payload)
                
                if "inputs_settings" in payload:
                    matrix_conn = payload["inputs_settings"].get("matrix_connections", {})
                    apply_matrix_to_hardware(matrix_conn)

                ws.send(json.dumps({"type": "ack", "status": "saved"}))
        except Exception as e:
            ws.send(json.dumps({"type": "error", "message": str(e)}))



@app.route('/')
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

    try:
        os.remove(file_path)

        if os.path.exists(file_path + '.422'): os.remove(file_path + '.422')
        
        # Обновляем пресет на SD-карте только после реального удаления файла
        current = load_preset()
        if current and current.get("inputs_settings", {}).get("active_hdmi_image") == filename:
            update_preset_hdmi_image(None)
            
        return jsonify({"status": "success", "message": f"Файл '{filename}' удален."})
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

    # Проверяем размер нового файла (с учетом будущего .422 кэша: width * height * 2)
    file.seek(0, os.SEEK_END)
    new_file_size = file.tell()
    file.seek(0)

    w, h = get_active_resolution()
    expected_cache_size = w * h * 2

    current_size = get_folder_size(PICTURES_FOLDER)
    if os.path.exists(file_path):
        current_size -= os.path.getsize(file_path)
    if os.path.exists(file_path + '.422'):
        current_size -= os.path.getsize(file_path + '.422')

    projected_size = current_size + new_file_size + expected_cache_size

    if projected_size > MAX_PICTURES_BYTES:
        used_mb = round(current_size / (1024 * 1024), 1)
        return jsonify({
            "status": "error",
            "warning": True,
            "error": f"Превышен лимит 250 МБ! Занято {used_mb} МБ. Освободите место."
        }), 413

    # 1. Сохраняем исходный PNG/JPEG
    file.save(file_path)
    
    # 2. Запускаем фоновую конвертацию 4:2:2 и автовывод (не блокируя ответ браузеру)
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