# PICO 4 Ultra TCP tracking

These profiles receive the front stereo pair and head IMU from the
PICO XR Gate sender. Capture Service listens on TCP 45700 for stereo and 45702
for IMU and publishes `camera0`, `camera1`, and `imu0` in SHM. Basalt VIO and
the runtime adapter publish `hmd_pose` and `runtime_hmd_pose` respectively.

## Start the profile

Use a Linux runtime package built with this profile, in Linux or WSL. Stop
any standalone Capture Service or Python preview server running on the
same input ports. Then run:

```bash
./run_xr_client.sh --config pico4_ultra
```

To build the package from source, use
`./devices/common/linux/scripts/build/install_xr_gate_out.sh`.
The default x64 package directory is `out/xr-gate`.

XR Client waits for the sender. Start the PICO sender from the separate
`pico-xrgate-live` directory in another terminal. For USB on Linux, use
`bash run-pico-live.sh --usb`. With Windows ADB and XR Gate in WSL, use
`run-pico-live.ps1 -Usb` on Windows. The default listener address is loopback.
For a direct LAN connection, run the launcher with a specific host address:

```bash
CPP_CAPTURE_INPUT_BIND_HOST=192.168.1.20 ./run_xr_client.sh --config pico4_ultra
```

Use that address as the sender's target. Keep the headset steady for VIO
initialization, then move it in view of a textured scene. The launcher waits
for both camera streams and IMU samples before starting tracking. This profile
starts at Capture Service and has no XREAL display-mode step.

From a source checkout with installed backend binaries, you can also use:

```bash
XR_ROOT_PROJECT="$PWD" python3 -m xr_client.xr_backend_client --config pico4_ultra
```

Add `--dry-run --once` to check profile resolution and launcher commands.

## Full-FOV KB4 profile

Start the receiver with:

```bash
./run_xr_client.sh --config pico4_ultra_kb4
```

In the updated headset sender directory, start it with:

```bash
bash run-pico-live.sh --usb --mode kb4
```

On Windows, pass `-Usb -Mode kb4` to `run-pico-live.ps1`. Both sides use
the same ports as the rectified profile. Use one profile at a time.

The [KB4 runtime transform](configs/xr_runtime_adapter/pico4_ultra_kb4.json)
adds 50° of local upward pitch to the HMD orientation. Mercury's camera-to-HMD
transform includes the inverse pitch to keep the hands aligned with the world.
The adapter raises the Basalt origin by 1.6 m along runtime Y for the HMD,
FRAME joints, Mercury hands, and spatial mesh. The offset sets the nominal
height at startup. Set `TRACKING_TRANSFORM_CONFIG` to a custom transform file
for a different mounting correction or startup height.

The sender rotates tag2 clockwise and tag3 counterclockwise by 90°, producing
upright 480×640 views without cropping or interpolation. Capture Service
publishes `camera0` (left, tag3) and `camera1` (right, tag2), as configured in the
[KB4 Capture YAML](configs/capture_service/pico_tcp_input_kb4.yaml).
Update the headset sender and this profile together. Older KB4 senders use
the same dimensions with a different camera order or orientation.
Basalt loads the [matching KB4 calibration](configs/basalt_vio/pico-basalt-kb4-left-first-calib.json).
FRAME uses the standard projection with the same left/right convention as XREAL.
For another headset, generate its calibration with the sender's
`prepare_pico_calibration.py --mode kb4`, then point `XR_TRACKING_BASALT_CALIB`
at its `pico-basalt-kb4-left-first-calib.json`. Both profiles publish the same
runtime pose stream for the desktop drivers.

### Hands, stereo video and spatial mesh

The KB4 profile starts Mercury, `xr_video` and `xr_spatial` from the same
Capture Service stereo pair. Mercury and `xr_spatial` use the Pico KB4
calibration. The runtime adapter places Mercury hand poses relative to the HMD
using the bundled factory-derived camera mounting estimate. For a different
unit or head mounting, use a measured `TRACKING_TRANSFORM_CONFIG`.

Install the Mercury models separately with `./download_mercury_models.sh` from
the packaged XR Gate directory. Mercury, video and spatial are optional
services. Set `RUN_HAND_TRACKING=0`, `RUN_XR_VIDEO=0` or `RUN_XR_SPATIAL=0`
before launching to omit any of them. Video is published over SHM.

## Calibration and paths

The following calibration paths apply to the rectified profile.

- [Capture YAML](configs/capture_service/pico_tcp_input.yaml) describes the
  640×480 GRAY8 input in sender order, with tag2 as `camera0`.
- [Basalt calibration](configs/basalt_vio/pico-basalt-calib.json) matches the
  sender's rectification maps for the headset used in the test recordings.
  [Factory parameters](configs/basalt_vio/pico-camera-factory.json) are the
  inputs to the sender's map generator. Rerun the sender's
  `prepare_pico_calibration.py` for another headset and point
  `XR_TRACKING_BASALT_CALIB` at its generated Basalt JSON.
- [Basalt parameters](configs/basalt_vio/basalt-vio-config.json) are the
  settings used for the offline replay. The profile uses the same estimator
  config for `--basalt-mode vo`, with IMU disabled by the runtime flag.
- [Runtime transform](configs/xr_runtime_adapter/pico4_ultra.json) maps
  Basalt's Z-up world to XR's Y-up world and aligns the initial HMD axes to
  the upright rectified camera view. This is a camera-derived mounting
  estimate for testing. Set `TRACKING_TRANSFORM_CONFIG` to use a measured
  head-to-IMU transform.

The sender performs rectification. Keep the Capture Service transforms at
identity and use the matching `rectification.bin` in the sender installation.

## Optional SteamVR and Monado desktop tests

The runtime adapter's SHM pose stream works with the existing generic
drivers. In Linux, start the PICO profile first. Then, from the same
XR Gate package, select the desired desktop runtime:

```bash
# Monado as an XCB window
XR_DEVICE_ENV="$PWD/devices/pico4_ultra/pico4_ultra.env" \
  ./devices/common/linux/scripts/monado_driver/start_monado_driver.sh
```

For OpenXR applications, select the generic driver's
`bin/drivers/generic/monado_driver/openxr_monado_xrgate.json` runtime manifest.

```bash
# Register the generic extended-SBS SteamVR driver
XR_DEVICE_ENV="$PWD/devices/pico4_ultra/pico4_ultra.env" \
  ./devices/common/linux/scripts/openvr_driver/register_driver.sh
```

The OpenVR command expects the generic 60 Hz extended-SBS variant. Build it
from the source checkout if it is missing, then run the registration command
from the installation containing that variant:

```bash
XR_OPENVR_DEVICE=generic XR_OPENVR_DISPLAY_MODE=extended_sbs \
XR_OPENVR_DISPLAY_FREQUENCY_HZ=60 \
CLONE_OPENVR=1 \
  bash drivers/openvr_driver/scripts/build_driver.sh
```

These modes present the pose through a PC desktop HMD using generic display
geometry. For PCVR display on the headset, an integration with a headset
streaming runtime must provide the compositor connection.

An existing Windows XR Gate OpenVR driver can also consume the runtime pose
from WSL. Start the PICO profile with `RUNTIME_APP_TCP=1` to publish the
standard runtime stream on loopback port 45810.
[Windows driver setup](../../drivers/openvr_driver/docs/WINDOWS.en.md)
