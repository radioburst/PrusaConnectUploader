from io import BytesIO
import subprocess
import requests
from requests.auth import HTTPDigestAuth
import glob
import time
import json
import os
import RPi.GPIO as GPIO
from PIL import Image, ImageDraw, ImageFont

# Load configuration from JSON file
config_path = os.path.join(os.path.dirname(__file__), 'config.json')
with open(config_path, 'r') as f:
    config = json.load(f)

# Extract configuration values
PRINTERS = config['printers']
INTERVAL_SECONDS = config['interval_seconds']

# --- CONFIGURATION ---
SNAPSHOT_URL = "https://connect.prusa3d.com/c/snapshot"
INFO_URL = "https://connect.prusa3d.com/c/info"
COOLDOWN_CYCLES = 2

# Global state for each printer's manual override (keyed by printer name)
manual_overrides = {}

# Initialize GPIO for each printer with LED control enabled
def init_gpio_for_printer(printer):
    if not printer.get('led_control_enabled', False):
        return
    
    led_pin = printer.get('led_pin')
    button_pin = printer.get('button_pin')
    
    if led_pin is None or button_pin is None:
        return
    
    printer_name = printer['name']
    manual_overrides[printer_name] = False
    
    try:
        # Clean up pins first if they were previously used
        try:
            GPIO.cleanup(led_pin)
            GPIO.cleanup(button_pin)
        except:
            pass
        
        GPIO.setup(led_pin, GPIO.OUT)
        GPIO.setup(button_pin, GPIO.IN)
        
        def toggle_light(channel):
            manual_overrides[printer_name] = not manual_overrides[printer_name]
            if manual_overrides[printer_name]:
                GPIO.output(led_pin, GPIO.HIGH)
                print(f"[{printer_name}] Manual Override: LED ON")
            else:
                GPIO.output(led_pin, GPIO.LOW)
                print(f"[{printer_name}] Manual Override: OFF (Back to Flashlight mode)")
        
        # Setup the "Listen" for button press
        GPIO.add_event_detect(button_pin, GPIO.FALLING, callback=toggle_light, bouncetime=300)
        GPIO.output(led_pin, GPIO.LOW)  # Initially turn LED off
        print(f"[{printer_name}] GPIO initialized successfully")
    except Exception as e:
        print(f"[{printer_name}] Warning: Could not initialize GPIO: {e}")
        print(f"[{printer_name}] Continuing without LED control...")
        printer['led_control_enabled'] = False

def get_printer_state(printer):
    """Return the normalized Prusa Link printer state, or None if unavailable."""
    try:
        ip = printer.get('prusa_link_ip')
        user = printer.get('prusa_link_user')
        password = printer.get('prusa_link_password')
        
        if not ip:
            print(f"[{printer['name']}] No Prusa Link IP configured, assuming printing")
            return "printing"
        
        url = f"http://{ip}/api/printer"
        auth = HTTPDigestAuth(user, password) if user and password else None
        
        response = requests.get(url, auth=auth, timeout=5)
        if response.status_code == 200:
            data = response.json()
            state = data.get('state', {}).get('text', '').strip().lower()
            if not state:
                print(f"[{printer['name']}] Prusa Link response did not include a printer state")
                return None
            print(f"[{printer['name']}] Printer state: {state}")
            return state
        else:
            print(f"[{printer['name']}] Prusa Link returned status {response.status_code}")
            return None
    except Exception as e:
        print(f"[{printer['name']}] Error checking printer status: {e}")
        return None

def should_capture_cycle(state, printer_runtime, printer_name):
    """Capture while printing and for two cycles after printing becomes operational."""
    previous_state = printer_runtime['last_state']

    if state == "printing":
        printer_runtime['cooldown_cycles'] = 0
        should_capture = True
    elif state == "operational":
        if previous_state == "printing":
            printer_runtime['cooldown_cycles'] = COOLDOWN_CYCLES
            print(f"[{printer_name}] Print finished; capturing {COOLDOWN_CYCLES} cooldown cycles")

        should_capture = printer_runtime['cooldown_cycles'] > 0
        if should_capture:
            printer_runtime['cooldown_cycles'] -= 1
    else:
        should_capture = False

    printer_runtime['last_state'] = state
    return should_capture

def get_real_temp(sensor_path=None):
    """Read temperature from a DS18B20 sensor"""
    try:
        if sensor_path:
            device_file = sensor_path
        else:
            # Fallback to auto-detect if no path specified
            device_file = glob.glob('/sys/bus/w1/devices/28*/w1_slave')[0]
        
        with open(device_file, 'r') as f:
            lines = f.readlines()
        if 'YES' in lines[0]:
            temp_string = lines[1][lines[1].find('t=')+2:]
            return f"{float(temp_string) / 1000.0:.1f}°C"
    except:
        return "N/A"

def update_cam_info(cam):
    # Sends resolution and name to Prusa Connect
    headers = {"fingerprint": cam["fingerprint"], "token": cam["token"], "content-type": "application/json"}
    payload = {
        "config": {
            "name": cam["name"],
            "driver": "V4L2",
            "resolution": {"width": cam["width"], "height": cam["height"]}
        }
    }
    requests.put(INFO_URL, headers=headers, json=payload)

def capture_camera(cam, printer):
    """Capture and process a camera snapshot in memory"""
    res_str = f"{cam['width']}x{cam['height']}"
    
    result = subprocess.run(
        ["fswebcam", "-d", cam["path"], "-r", res_str, "--no-banner", "-S", "5", "-"],
        check=True,
        stdout=subprocess.PIPE,
    )

    with Image.open(BytesIO(result.stdout)) as img:
        if cam["overlay_temp"]:
            draw = ImageDraw.Draw(img)

            font_size = int(cam["width"] / 35)
            try:
                font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", font_size)
            except:
                font = ImageFont.load_default()

            temp_sensor_path = printer.get('temp_sensor_path')
            text = f"Enclosure: {get_real_temp(temp_sensor_path)}"
            bbox = draw.textbbox((20, 20), text, font=font)
            rect_bg = [bbox[0]-8, bbox[1]-8, bbox[2]+8, bbox[3]+8]
            draw.rectangle(rect_bg, fill=(255, 255, 255))
            text_color = (255, 128, 0)
            draw.text((20, 20), text, fill=text_color, font=font)

        output = BytesIO()
        img.save(output, format="JPEG")
        return output.getvalue()

def upload_camera(snapshot, cam, printer):
    headers = {"fingerprint": cam["fingerprint"], "token": cam["token"], "content-type": "image/jpg"}
    r = requests.put(SNAPSHOT_URL, headers=headers, data=snapshot, timeout=15)
    if r.status_code not in [200, 204]:
        print(f"[{printer['name']}] Server rejected {cam['name']} with code {r.status_code}: {r.text}")
        r.raise_for_status()
    else:
        print(f"[{printer['name']}] Successfully uploaded {cam['name']}")

if __name__ == "__main__":
    try:
        GPIO.cleanup()
    except:
        pass
    GPIO.setwarnings(False)
    GPIO.setmode(GPIO.BCM)
    
    # Initialize GPIO and cameras for each printer
    for printer in PRINTERS:
        print(f"Initializing printer: {printer['name']}")
        init_gpio_for_printer(printer)
        
        for cam in printer['cameras']:
            try:
                update_cam_info(cam)
                print(f"[{printer['name']}] Initialized camera: {cam['name']}")
            except Exception as e:
                print(f"[{printer['name']}] Failed to init {cam['name']}: {e}")
    
    print(f"Starting camera upload loop (interval: {INTERVAL_SECONDS}s)")
    printer_runtime = {
        printer['name']: {'last_state': None, 'cooldown_cycles': 0}
        for printer in PRINTERS
    }
    
    while True:
        for printer in PRINTERS:
            printer_name = printer['name']
            led_enabled = printer.get('led_control_enabled', False)
            led_pin = printer.get('led_pin')
            
            state = get_printer_state(printer)
            if state is None:
                print(f"[{printer_name}] Printer state unavailable, skipping this cycle")
                continue

            if not should_capture_cycle(state, printer_runtime[printer_name], printer_name):
                print(f"[{printer_name}] No print or cooldown capture due")
                continue
            
            snapshots = []
            try:
                if led_enabled and led_pin is not None:
                    manual = manual_overrides.get(printer_name, False)
                    if not manual:
                        GPIO.output(led_pin, GPIO.HIGH)
                        time.sleep(1)  # Wait for camera exposure to adjust

                for cam in printer['cameras']:
                    try:
                        snapshot = capture_camera(cam, printer)
                        snapshots.append((cam, snapshot))
                    except Exception as e:
                        print(f"[{printer_name}] Error on {cam['name']}: {e}")
            finally:
                if led_enabled and led_pin is not None:
                    manual = manual_overrides.get(printer_name, False)
                    if not manual:
                        GPIO.output(led_pin, GPIO.LOW)

            for cam, snapshot in snapshots:
                try:
                    upload_camera(snapshot, cam, printer)
                    print(f"[{printer_name}] Updated {cam['name']} ({cam['width']}x{cam['height']})")
                except Exception as e:
                    print(f"[{printer_name}] Error on {cam['name']}: {e}")
        
        time.sleep(INTERVAL_SECONDS)  # sleep until next cycle