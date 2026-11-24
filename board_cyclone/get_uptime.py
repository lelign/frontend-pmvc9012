from datetime import datetime, timedelta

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

print(f"Система работает уже: {get_uptime()}")
print(f"текущее время: {get_curr_time()}")