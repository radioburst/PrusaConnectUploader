import base64
from io import BytesIO
import hmac
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import subprocess
import requests
from requests.auth import HTTPDigestAuth
import glob
import time
import json
import os
import RPi.GPIO as GPIO
import threading
from urllib.parse import urlsplit
from PIL import Image, ImageDraw, ImageFont

# Load configuration from JSON file
config_path = os.path.join(os.path.dirname(__file__), 'config.json')
with open(config_path, 'r') as f:
    config = json.load(f)

# Extract configuration values
PRINTERS = config['printers']
INTERVAL_SECONDS = config['interval_seconds']
STREAM_CONFIG = config.get('stream_server', {})
STREAM_ENABLED = STREAM_CONFIG.get('enabled', False)
STREAM_BIND = STREAM_CONFIG.get('bind', '0.0.0.0')
STREAM_PORT = STREAM_CONFIG.get('port', 8080)
STREAM_USERNAME = STREAM_CONFIG.get('username', '')
STREAM_PASSWORD = STREAM_CONFIG.get('password', '')
STREAM_FRAME_INTERVAL = STREAM_CONFIG.get('frame_interval_seconds', 1.0)

if STREAM_ENABLED:
    if not STREAM_USERNAME or not STREAM_PASSWORD:
        raise ValueError("stream_server requires a non-empty username and password")
    if not isinstance(STREAM_PORT, int) or not 1 <= STREAM_PORT <= 65535:
        raise ValueError("stream_server.port must be between 1 and 65535")
    if not isinstance(STREAM_FRAME_INTERVAL, (int, float)) or STREAM_FRAME_INTERVAL <= 0:
        raise ValueError("stream_server.frame_interval_seconds must be greater than zero")

# --- CONFIGURATION ---
SNAPSHOT_URL = "https://connect.prusa3d.com/c/snapshot"
INFO_URL = "https://connect.prusa3d.com/c/info"
COOLDOWN_CYCLES = 2

# Global state for each printer's manual override (keyed by printer name)
manual_overrides = {}
stream_viewers = {printer['name']: 0 for printer in PRINTERS}
capture_lights = set()
light_state_lock = threading.RLock()
camera_locks = {}
camera_locks_lock = threading.Lock()
stream_cameras = {}
for printer in PRINTERS:
    for cam in printer['cameras']:
        stream_id = str(len(stream_cameras))
        stream_cameras[stream_id] = (printer, cam)

def update_printer_light(printer):
    """Keep the light on while manually overridden, streaming, or capturing."""
    printer_name = printer['name']
    led_pin = printer.get('led_pin')
    if not printer.get('led_control_enabled', False) or led_pin is None:
        return

    with light_state_lock:
        light_on = (
            manual_overrides.get(printer_name, False)
            or stream_viewers.get(printer_name, 0) > 0
            or printer_name in capture_lights
        )
        GPIO.output(led_pin, GPIO.HIGH if light_on else GPIO.LOW)

def set_capture_light(printer, enabled):
    printer_name = printer['name']
    with light_state_lock:
        if enabled:
            capture_lights.add(printer_name)
        else:
            capture_lights.discard(printer_name)
    update_printer_light(printer)

def change_stream_viewers(printer, increment):
    printer_name = printer['name']
    with light_state_lock:
        stream_viewers[printer_name] = max(0, stream_viewers.get(printer_name, 0) + increment)
    update_printer_light(printer)

def get_camera_lock(cam):
    with camera_locks_lock:
        return camera_locks.setdefault(cam['path'], threading.Lock())

def stream_authorized(handler):
    expected = "Basic " + base64.b64encode(
        f"{STREAM_USERNAME}:{STREAM_PASSWORD}".encode("utf-8")
    ).decode("ascii")
    provided = handler.headers.get("Authorization", "")
    if hmac.compare_digest(provided, expected):
        return True

    handler.send_response(401)
    handler.send_header("WWW-Authenticate", 'Basic realm="Printer cameras"')
    handler.send_header("Content-Length", "0")
    handler.end_headers()
    return False

class VideoStreamServer(ThreadingHTTPServer):
    daemon_threads = True

class VideoStreamHandler(BaseHTTPRequestHandler):
    daemon_threads = True

    def do_GET(self):
        if not stream_authorized(self):
            return

        request_path = urlsplit(self.path).path
        if request_path == "/":
            links = "".join(
                f'<li>{html.escape(printer["name"])} — {html.escape(cam["name"])}: '
                f'<a href="/stream/{stream_id}">/stream/{stream_id}</a></li>'
                for stream_id, (printer, cam) in stream_cameras.items()
            )
            body = (
                "<!doctype html><html><body><h1>Printer camera streams</h1>"
                f"<ul>{links}</ul></body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        prefix = "/stream/"
        stream_id = request_path[len(prefix):] if request_path.startswith(prefix) else ""
        camera_entry = stream_cameras.get(stream_id)
        if camera_entry is None:
            self.send_error(404, "Unknown camera stream")
            return

        printer, cam = camera_entry
        change_stream_viewers(printer, 1)
        try:
            try:
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()

                last_slow_capture_warning = time.monotonic() - 30
                while True:
                    frame_started = time.monotonic()
                    try:
                        snapshot = capture_camera(cam, printer, skip_frames=0)
                    except (OSError, subprocess.CalledProcessError) as error:
                        print(f"[{printer['name']}] Stream capture failed for {cam['name']}: {error}")
                        remaining = STREAM_FRAME_INTERVAL - (time.monotonic() - frame_started)
                        if remaining > 0:
                            time.sleep(remaining)
                        continue

                    capture_duration = time.monotonic() - frame_started
                    if (
                        capture_duration > STREAM_FRAME_INTERVAL
                        and time.monotonic() - last_slow_capture_warning >= 30
                    ):
                        print(
                            f"[{printer['name']}] Stream capture for {cam['name']} took "
                            f"{capture_duration:.1f}s (configured frame interval: "
                            f"{STREAM_FRAME_INTERVAL:.1f}s)"
                        )
                        last_slow_capture_warning = time.monotonic()

                    frame = (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(snapshot)}\r\n\r\n".encode("ascii")
                        + snapshot
                        + b"\r\n"
                    )
                    self.wfile.write(frame)
                    self.wfile.flush()
                    remaining = STREAM_FRAME_INTERVAL - (time.monotonic() - frame_started)
                    if remaining > 0:
                        time.sleep(remaining)
            except OSError:
                pass
        finally:
            change_stream_viewers(printer, -1)

    def log_message(self, format, *args):
        print(f"[Video] {self.address_string()} - {format % args}")

def start_stream_server():
    if not STREAM_ENABLED:
        print("Video stream server disabled in configuration")
        return

    try:
        server = VideoStreamServer((STREAM_BIND, STREAM_PORT), VideoStreamHandler)
    except OSError as error:
        print(f"Warning: Could not start video stream server: {error}")
        return

    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Video stream server listening on {STREAM_BIND}:{STREAM_PORT}")
    for stream_id, (printer, cam) in stream_cameras.items():
        print(f"[{printer['name']}] {cam['name']} stream: /stream/{stream_id}")

# Initialize GPIO for each printer with LED control enabled
def init_gpio_for_printer(printer):
    if not printer.get('led_control_enabled', False):
        return
    
    led_pin = printer.get('led_pin')
    button_pin = printer.get('button_pin')
    
    if led_pin is None:
        return
    
    printer_name = printer['name']
    manual_overrides[printer_name] = False
    
    try:
        # Clean up pins first if they were previously used
        try:
            GPIO.cleanup(led_pin)
            if button_pin is not None:
                GPIO.cleanup(button_pin)
        except:
            pass
        
        GPIO.setup(led_pin, GPIO.OUT)
        if button_pin is not None:
            GPIO.setup(button_pin, GPIO.IN)

            def toggle_light(channel):
                with light_state_lock:
                    manual_overrides[printer_name] = not manual_overrides[printer_name]
                    override_enabled = manual_overrides[printer_name]
                update_printer_light(printer)
                if override_enabled:
                    print(f"[{printer_name}] Manual Override: LED ON")
                else:
                    print(f"[{printer_name}] Manual Override: OFF (Back to automatic light control)")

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

def capture_camera(cam, printer, skip_frames=5):
    """Capture and process a camera snapshot in memory"""
    res_str = f"{cam['width']}x{cam['height']}"
    
    with get_camera_lock(cam):
        result = subprocess.run(
            ["fswebcam", "-d", cam["path"], "-r", res_str, "--no-banner", "-S", str(skip_frames), "-"],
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
    start_stream_server()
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
                set_capture_light(printer, True)
                if led_enabled and led_pin is not None:
                    time.sleep(1)  # Wait for camera exposure to adjust

                for cam in printer['cameras']:
                    try:
                        snapshot = capture_camera(cam, printer)
                        snapshots.append((cam, snapshot))
                    except Exception as e:
                        print(f"[{printer_name}] Error on {cam['name']}: {e}")
            finally:
                set_capture_light(printer, False)

            for cam, snapshot in snapshots:
                try:
                    upload_camera(snapshot, cam, printer)
                    print(f"[{printer_name}] Updated {cam['name']} ({cam['width']}x{cam['height']})")
                except Exception as e:
                    print(f"[{printer_name}] Error on {cam['name']}: {e}")
        
        time.sleep(INTERVAL_SECONDS)  # sleep until next cycle