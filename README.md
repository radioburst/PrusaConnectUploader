# PrusaConnectUploader
Uploads Snapshots to Prusa Connect and supports Enclosure Temp. 
This is a solution for everyone who switched from OctoPrint to Prusa Connect.
With the MK3.5 Upgrade I started to use Prusa Connect but I couldn't show my Enclosure Temp any more and I needed to upload Snapshots from my two Webcams to PrusaConnect somehow so this is what I came up with. I also use it now for uploading pic to prusa connect for my core one. So I use one rapsi two printers and three cams. Two for the MK3.5 and one for the Core one. 

**Now supports multiple printers on a single Raspberry Pi!**

![Example Pic](images/example.png)

## Disclaimer
This Docu is mainly made for my future self. But please feel free to add and improve!

## How it works
Basically I use fswebcam to get snapshots from my USB cameras and add the enclosure temperature as an overlay because Prusa Connect has no enclosure temperature endpoint. When LED control is enabled, the script turns on the light, captures all cameras, then turns it off before uploading. Captures and processed images are kept in memory rather than written to disk. A connected button can override the automatic light control and keep the light on.

### Multiple Printer Support
You can now configure multiple printers on a single Raspberry Pi. Each printer can have:
- Multiple cameras with individual settings
- Optional LED control (can be enabled/disabled per printer)
- Individual GPIO pins for LED and button control
- Prusa Link integration to check if printer is online before uploading

The script uploads snapshots while the printer state is `Printing`. When the state changes from `Printing` to `Operational`, it takes and uploads two more snapshot cycles, then stops until printing starts again. If the printer state cannot be fetched, that cycle is skipped without changing the remembered state.

An optional MJPEG server can also provide live camera feeds. It uses the same camera capture path as the uploader, so access to each physical camera is serialized. The printer light stays on while at least one stream viewer is connected, and returns to automatic print/cooldown behavior after the last viewer disconnects. The button override continues to work. A global brightness slider controls the LED PWM duty cycle in every mode; changes are saved in `config.json` and default to 100%.

## Dependencies
* fswebcam
* python3-requests
* python3-rpi.gpio
* python3-pil

```bash
sudo apt install python3-requests python3-rpi.gpio python3-pil fswebcam
```

or pip

```bash
pip3 install requests RPi.GPIO Pillow
```

## Systemd
I added a simple systemd service to start and stop the service
Just add the prusa-uploader.service. file to your systemd config.

```bash
sudo cp prusa-uploader.service /etc/systemd/system/prusa-uploader.service
sudo systemctl daemon-reload

sudo systemctl enable prusa-uploader.service
sudo systemctl start/stop prusa-uploader.service
```

## Get Camera Ids
```bash
ls /dev/v4l/by-id/
```

## Test Cam
```bash
fswebcam -d /dev/v4l/by-id/usb-Logitech_Webcam_C270_ABC123-video-index0 image.jpg
```

## Configuration
Copy `config.example.json` to `config.json` and edit with your settings:
```bash
cp config.example.json config.json
```

Edit the configuration file with your printer and camera details.

### Top-Level Parameters
| parameter | description |
| --------- | ---------- |
| interval_seconds | Time in seconds between camera uploads |
| brightness_percent | Global LED brightness from 0 to 100 (default: 100) |
| stream_server | Optional live video server settings; see below |
| printers | Array of printer configurations |

### Live Video Server
Add a `stream_server` object to `config.json` to enable live video:

| parameter | description |
| --------- | ---------- |
| enabled | Set to `true` to start the MJPEG server (default: `false`) |
| bind | Interface address to listen on; `0.0.0.0` listens on all interfaces |
| port | HTTP port (default: `8080`) |
| username | Required HTTP Basic Authentication username |
| password | Required HTTP Basic Authentication password; use a long unique value |
| frame_interval_seconds | Delay between frames per viewer (default: `1.0`) |

The server provides a protected camera list and brightness slider at `http://<raspberry-pi>:8080/`, plus stream URLs at `/stream/0`, `/stream/1`, etc., in the same order as cameras appear in the configuration. In Home Assistant, add the **MJPEG IP Camera** integration (not Generic Camera), using the stream URL and the configured username/password.

Keep the server accessible only from trusted networks such as your VPN. Do not forward its port directly to the internet. Basic Authentication does not encrypt HTTP traffic; access it over your VPN.

### Printer Parameters
| parameter | description |
| --------- | ---------- |
| name | Printer name (for logging) |
| prusa_link_ip | IP address or hostname of the printer |
| prusa_link_user | Prusa Link username (usually "maker") |
| prusa_link_password | Prusa Link password |
| led_control_enabled | Enable/disable LED flashlight control (true/false) |
| led_pin | GPIO pin number for LED control (can be null if disabled) |
| button_pin | GPIO pin number for button (can be null if disabled) |
| cameras | Array of camera configurations for this printer |

### Camera Parameters
| parameter | description |
| --------- | ---------- |
| name | Display Name for Prusa Connect |
| fingerprint | Just some random min 16byte long string |
| token | Token from Prusa Connect |
| path | Camera ID for fswebcam (use `ls /dev/v4l/by-id/`) |
| width | Camera resolution width |
| height | Camera resolution height |
| overlay_temp | Enable/disable temperature overlay (true/false) |

### Example Configuration
```json
{
    "interval_seconds": 20,
    "printers": [
        {
            "name": "MK3S Printer",
            "prusa_link_ip": "192.168.1.100",
            "prusa_link_user": "maker",
            "prusa_link_password": "your_password",
            "led_control_enabled": true,
            "led_pin": 26,
            "button_pin": 2,
            "cameras": [
                {
                    "name": "Top Camera",
                    "fingerprint": "Top_Cam_MK3S",
                    "token": "your-prusa-connect-token",
                    "path": "/dev/v4l/by-id/usb-Camera-video-index0",
                    "width": 1280,
                    "height": 720,
                    "overlay_temp": true
                }
            ]
        },
        {
            "name": "Core =ne Printer",
            "prusa_link_ip": "192.168.1.101",
            "prusa_link_user": "maker",
            "prusa_link_password": "your_password",
            "led_control_enabled": false,
            "led_pin": null,
            "button_pin": null,
            "cameras": [
                {
                    "name": "Core One Camera",
                    "fingerprint": "Core One Camera",
                    "token": "your-prusa-connect-token",
                    "path": "/dev/v4l/by-id/usb-Camera2-video-index0",
                    "width": 1920,
                    "height": 1080,
                    "overlay_temp": false
                }
            ]
        }
    ]
}
```

## Prusa Connect
Simply add a new "Other Cam" and copy the Token to your config.

## Circuit Schematic

### LED/Flashlight Control (GPIO 26 with MOSFET)

```
                           +12V (or appropriate voltage for LED)
                            |
                            |
                     [LED/Flashlight]
                            |
                            |
                            D (Drain)
GPIO 26 ----[1kΩ]---------- G (MOSFET - N-Channel)
                     |      S (Source)
                     |      |
                  [10kΩ]    |
                (pull-down) |
                     |      |
                    GND    GND
```

### Momentary Switch/Button (GPIO 2 with Pull-Up)

```
                    +3.3V
                     |
                  [10kΩ]
                 (pull-up)
                     |
    GPIO 2 ----------+
                     |
                    [S] Momentary Switch
                     |
                    GND
```

### Component Notes
- **MOSFET**: Use N-Channel like 2N7000 or IRLZ44N (depending on LED current)
- **Gate Resistor (1kΩ)**: Limits current from GPIO to MOSFET gate
- **Pull-down Resistor (10kΩ)**: Ensures MOSFET is OFF when GPIO is not driven
- **Pull-up Resistor (10kΩ)**: Keeps GPIO 2 HIGH when button not pressed
- **Momentary Switch**: Normally open, connects to GND when pressed
- **LED**: Add appropriate current-limiting resistor in series with LED

### Raspberry Pi Pins
- GPIO 26 (Physical Pin 37)
- GPIO 2 (Physical Pin 3)
- GND (Physical Pin 6, 9, 14, 20, 25, 30, 34, or 39)
- 3.3V (Physical Pin 1 or 17)

### Operation
1. GPIO 26 HIGH → MOSFET ON → LED lights up
2. Button press → GPIO 2 pulled LOW (falling edge) → Toggle override mode
