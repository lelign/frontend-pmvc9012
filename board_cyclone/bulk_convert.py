#!/usr/bin/env python3
import os
import sys
import ctypes

MEDIA_DIR = "/media/pictures"
SO_PATH = "/usr/bin/frontend-pmvc9012/pack422.so"

# Правильная маска профилей PMVC-9012 (Точки в именах, WxH для SD-форматов)
VIDEO_PROFILES = {
    "1920x1080_p": {"width": 1920, "height": 1080, "is_interlaced": 0, "is_uyvy": 1},
    "1920x1080_i": {"width": 1920, "height": 1080, "is_interlaced": 1, "is_uyvy": 1},
    "1280x720_p":  {"width": 1280, "height": 720,  "is_interlaced": 0, "is_uyvy": 1},
    "720x576_i":   {"width": 720,  "height": 576,  "is_interlaced": 1, "is_uyvy": 1}, # PAL
    "720x486_i":   {"width": 720,  "height": 486,  "is_interlaced": 1, "is_uyvy": 1}  # NTSC (BFF)
}

try:
    from PIL import Image
except ImportError:
    print("[ERROR] На плате не установлен пакет Pillow (python3-pillow).")
    sys.exit(1)

if not os.path.exists(SO_PATH):
    print(f"[ERROR] Библиотека {SO_PATH} не найдена!")
    sys.exit(1)

lib = ctypes.CDLL(SO_PATH)
lib.pack_ycbcr_to_422_v2.argtypes = [
    ctypes.c_char_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_int, ctypes.c_int
]
lib.pack_ycbcr_to_422_v2.restype = None

def convert_single_image(filename):
    src_path = os.path.join(MEDIA_DIR, filename)
    print(f"\nОбработка: {filename}...")
    
    try:
        img = Image.open(src_path).convert('YCbCr')
        
        for profile_name, params in VIDEO_PROFILES.items():
            w, h = params["width"], params["height"]
            resized_img = img.resize((w, h), Image.Resampling.LANCZOS)
            ycbcr_444_bytes = resized_img.tobytes()
            dst_buffer = ctypes.create_string_buffer(w * h * 2)
            
            lib.pack_ycbcr_to_422_v2(
                ycbcr_444_bytes,
                dst_buffer,
                w,
                h,
                params["is_uyvy"],
                params["is_interlaced"]
            )
            
            # Внимание: здесь теперь точка вместо нижнего подчеркивания
            out_name = f"{filename}.{profile_name}.422"
            out_path = os.path.join(MEDIA_DIR, out_name)
            with open(out_path, "wb") as f:
                f.write(dst_buffer.raw)
                
            print(f"  -> Сгенерирован кэш: {out_name}")
            
    except Exception as e:
        print(f"  [SKIP] Ошибка файла {filename}: {e}")

if __name__ == "__main__":
    valid_extensions = ('.png', '.jpg', '.jpeg', '.PNG', '.JPG', '.JPEG')
    files = [f for f in os.listdir(MEDIA_DIR) if f.endswith(valid_extensions) and f != "pmvc9012.png" and not f.count('.422')]
    
    if not files:
        print("Нет новых файлов для конвертации.")
        sys.exit(0)
        
    print(f"Начинаем массовую корректную конвертацию {len(files)} файлов...")
    for f in files:
        convert_single_image(f)
    print("\n[SUCCESS] Конвертация по новой маске завершена!")
