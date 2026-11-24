from flask import Flask, render_template, request, jsonify, send_from_directory
from flask_sock import Sock
from PIL import Image
import os
import subprocess
import json
from datetime import datetime
from werkzeug.utils import secure_filename


PICTURES_FOLDER = '/media/pictures'
# 250 МБ
MAX_PICTURES_BYTES = 250 * 1024 * 1024
# Предупреждение при заполнении
WARN_THRESHOLD_RATIO = 0.80


# Путь на энергонезависимом разделе SD-карты (сохраняется после reboot)
PRESET_FILE = '/etc/pmvc9012/preset.json'
# Дубликат в /tmp для совместимости с внешними скриптами/демонами
TMP_JSON_LOG = '/tmp/frontend_json'

# Поставьте True, пока в Quartus не разведены регистры матрицы (защита от зависания шины AXI).
# Когда регистры в Quartus будут готовы, переключите на False.
FPGA_SIMULATION_MODE = True

app = Flask(__name__, template_folder='templates')
sock = Sock(app)

FPGA_BRIDGE_BASE = 0xFF200000 
UPLOAD_FOLDER = '/tmp'

OUTPUT_REG_OFFSETS = {
    "PRG": 0, "В1": 4, "В2": 8, "В3": 12, "В4": 16,
    "В5": 20, "В6": 24, "В7": 28, "В8": 32, "В9": 36, "В10": 40
}

def get_folder_size(folder_path: str) -> int:
    """Подсчитывает общий размер всех файлов в папке в байтах."""
    total = 0
    if not os.path.exists(folder_path):
        return 0
    for entry in os.scandir(folder_path):
        if entry.is_file():
            total += entry.stat().st_size
    return total

def render_image_to_hdmi(file_path: str) -> str:
    """Конвертирует указанный файл в RGB 1024x768 и выводит в /dev/fb0."""
    img = Image.open(file_path)
    img = img.resize((1024, 768))
    raw_data = img.convert('RGB').tobytes()
    
    if os.path.exists('/dev/fb0'):
        with open('/dev/fb0', 'wb') as fb:
            fb.write(raw_data)
        return "выведено на HDMI (/dev/fb0)"
    return "сохранено (без /dev/fb0)"

def apply_matrix_to_hardware(connections: dict):
    """Записывает таблицу коммутации в регистры FPGA (с защитой от сбоя шины)."""
    fallback_lines = []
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
    # 1. При подключении нового клиента сразу отправляем ему сохраненный пресет
    current_preset = load_preset()
    if current_preset:
        ws.send(json.dumps({
            "type": "load_preset",
            "preset": current_preset
        }, ensure_ascii=False))

    # 2. Основной цикл приема сообщений
    while True:
        data = ws.receive()
        if data is None:
            break
        if data == 'ping':
            ws.send('pong')
            continue

        try:
            payload = json.loads(data)
            if isinstance(payload, dict) and payload.get("type") == "state_sync":
                payload["server_timestamp"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                save_preset(payload)
                
                # Если пришли настройки матрицы — применяем их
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
    files = []
    for entry in os.scandir(PICTURES_FOLDER):
        if entry.is_file() and entry.name.lower().endswith(('.png', '.jpg', '.jpeg')):
            files.append({
                "name": entry.name,
                "size_kb": round(entry.stat().st_size / 1024, 1)
            })
    files.sort(key=lambda x: x["name"].lower())
    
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

    os.makedirs(PICTURES_FOLDER, exist_ok=True)
    
    # Очищаем оригинальное имя файла от опасных символов пути
    filename = secure_filename(file.filename)
    # for cyrillic
    # filename = os.path.basename(file.filename)

    if not filename:
        filename = f"image_{int(datetime.now().timestamp())}.png"
        
    file_path = os.path.join(PICTURES_FOLDER, filename)

    # Узнаем размер загружаемого файла
    file.seek(0, os.SEEK_END)
    new_file_size = file.tell()
    file.seek(0)

    # Считаем текущий размер папки (если перезаписываем существующий файл — вычитаем его старый размер)
    current_size = get_folder_size(PICTURES_FOLDER)
    if os.path.exists(file_path):
        current_size -= os.path.getsize(file_path)

    projected_size = current_size + new_file_size

    # Проверка жесткого лимита 250 МБ
    if projected_size > MAX_PICTURES_BYTES:
        used_mb = round(current_size / (1024 * 1024), 1)
        return jsonify({
            "status": "error",
            "warning": True,
            "error": f"Превышен лимит 250 МБ! Занято {used_mb} МБ. Освободите место в /media/pictures."
        }), 413

    # Сохраняем файл под оригинальным именем в /media/pictures
    file.save(file_path)
    used_mb = round(projected_size / (1024 * 1024), 1)
    usage_percent = round((projected_size / MAX_PICTURES_BYTES) * 100, 1)

    try:
        # Конвертация и вывод на HDMI (/dev/fb0)
        # img = Image.open(file_path)
        # img = img.resize((1024, 768))
        # raw_data = img.convert('RGB').tobytes()

        fb_msg = render_image_to_hdmi(file_path)

        update_preset_hdmi_image(filename)
        
        fb_msg = "выведено на HDMI (/dev/fb0)" if os.path.exists('/dev/fb0') else "сохранено (без /dev/fb0)"
        if os.path.exists('/dev/fb0'):
            with open('/dev/fb0', 'wb') as fb:
                fb.write(raw_data)

        # Формируем ответ с проверкой предупреждения (> 80%)
        is_warning = projected_size >= (MAX_PICTURES_BYTES * WARN_THRESHOLD_RATIO)
        msg = f"Файл '{filename}' {fb_msg}. Занято: {used_mb} / 250 МБ ({usage_percent}%)."
        if is_warning:
            msg = f"ВНИМАНИЕ: Папка /media/pictures заполнена на {usage_percent}% ({used_mb} / 250 МБ)! " + msg

        return jsonify({
            "status": "success",
            "warning": is_warning,
            "used_mb": used_mb,
            "max_mb": 250,
            "message": msg
        })
            
    except Exception as e:
        return jsonify({"error": f"Ошибка обработки изображения: {str(e)}"}), 500

# @app.route('/api/hdmi/upload', methods=['POST'])
# def upload_image():
#     if 'file' not in request.files:
#         return jsonify({"error": "No file part"}), 400
        
#     file = request.files['file']
#     if file.filename == '':
#         return jsonify({"error": "No selected file"}), 400

#     file_path = os.path.join(UPLOAD_FOLDER, 'hdmi_output.png')
#     file.save(file_path)

#     try:
#         img = Image.open(file_path)
#         img = img.resize((1024, 768))
#         raw_data = img.convert('RGB').tobytes()
        
#         if os.path.exists('/dev/fb0'):
#             with open('/dev/fb0', 'wb') as fb:
#                 fb.write(raw_data)
#             return jsonify({"status": "success", "message": "Изображение выведено на HDMI (/dev/fb0)"})
#         else:
#             return jsonify({"status": "success", "message": "Файл сохранен в /tmp, но /dev/fb0 не найден"})
            
#     except Exception as e:
#         return jsonify({"error": str(e)}), 500

# --- При старте сервиса сразу восстанавливаем состояние матрицы на железе ---
# --- При старте сервиса восстанавливаем матрицу И последнюю картинку на HDMI ---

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
