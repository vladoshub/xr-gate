# Adding a device to XR Gate

PICO 4 Ultra in [PR #45](https://github.com/vladoshub/xr-gate/pull/45) is an example of adding a device through the existing TCP capture pipeline. The steps below use its `pico4_ultra_kb4` profile.

## Frame stream expected from the device

Capture Service receives stereo frames over the **XRCI v1** protocol on TCP port **45700** in this profile. [TCP input protocol](https://github.com/vladoshub/xr-gate/blob/5082a5d1297341f006e17157ea08eee75c44b7bf/capture_service_cpp/docs/tcp_input_protocol.md)

| Field | PICO 4 Ultra KB4 example |
| --- | --- |
| Views announced in `HELLO` | `left`, then `right` |
| Image format | `gray8`, one byte per pixel, packed rows with no padding |
| Dimensions | **480 × 640** pixels per view, width × height |
| Orientation | Upright fisheye images with the original field of view |
| Camera order | Physical left (`tag3`) first, physical right (`tag2`) second |
| Frame grouping | One synchronized stereo pair per `FRAME_SET` |

Frame dimensions are fixed for the selected capture profile. Capture Service checks the dimensions in `HELLO` against `camera.primary`. To use another size, select a profile with matching input dimensions and use calibration for the images it publishes. For example, the rectified PICO profile expects **640 × 480** pixels per view. [Rectified Capture Service YAML](https://github.com/vladoshub/xr-gate/blob/5082a5d1297341f006e17157ea08eee75c44b7bf/devices/pico4_ultra/configs/capture_service/pico_tcp_input.yaml)

The little-endian `FRAME_SET` body contains a `uint64` sequence number, a `uint64` acquisition timestamp in monotonic nanoseconds, and the left and right image planes in that order. For this profile the body is **614,416 bytes** plus the 12-byte XRCI header. Sequence numbers and timestamps advance with each pair.

## What we added in XR Gate

1. **Register the capture profile.** Add a device directory under `../devices` and a Capture Service YAML with the transport, frame size, view order, and published stream names. For PICO KB4 we used `sender_capture` timestamps and published the two views to shared memory as `camera0` and `camera1`. The PICO VIO profile also publishes `imu0` from its separate IMU input. [PICO Capture Service YAML](https://github.com/vladoshub/xr-gate/blob/5082a5d1297341f006e17157ea08eee75c44b7bf/devices/pico4_ultra/configs/capture_service/pico_tcp_input_kb4.yaml)
2. **Match calibration to the published images.** Add a Basalt profile for the exact dimensions, orientation, camera order, and projection model. We added KB4 intrinsics, distortion coefficients, and camera-to-IMU transforms for VIO. Mercury and spatial reconstruction use the same camera geometry, and the video backend uses the upright frames directly. [PICO KB4 calibration](https://github.com/vladoshub/xr-gate/blob/5082a5d1297341f006e17157ea08eee75c44b7bf/devices/pico4_ultra/configs/basalt_vio/pico-basalt-kb4-left-first-calib.json)
3. **Connect the backends and runtime.** Add a host profile under `../xr_client/configs` that selects the device environment and waits for the capture streams before starting tracking. For PICO, Basalt publishes `hmd_pose`, and the runtime adapter applies the device's axis and mounting transforms before publishing `runtime_hmd_pose` for the generic desktop drivers. The same profile connects Mercury, FRAME body tracking, stereo video, and spatial reconstruction. [PICO host profile](https://github.com/vladoshub/xr-gate/blob/5082a5d1297341f006e17157ea08eee75c44b7bf/xr_client/configs/pico4_ultra_kb4.json) · [PICO runtime transform](https://github.com/vladoshub/xr-gate/blob/5082a5d1297341f006e17157ea08eee75c44b7bf/devices/pico4_ultra/configs/xr_runtime_adapter/pico4_ultra_kb4.json)
4. **Include the profile in the Linux release.** Add the device ID to `XR_PACKAGE_PROFILES` and check that packaging includes the host profiles, capture YAML, and calibrations. In the packaged runtime, verify that both camera streams advance with matching pair timestamps, then confirm that the tracking and runtime pose streams advance. [Package profiles](https://github.com/vladoshub/xr-gate/blob/5082a5d1297341f006e17157ea08eee75c44b7bf/devices/common/linux/scripts/build/xr_gate_out_env.sh) · [Package file checks](https://github.com/vladoshub/xr-gate/blob/5082a5d1297341f006e17157ea08eee75c44b7bf/devices/common/linux/scripts/build/package_device_out.sh)

## Calibrate with Kalibr when factory calibration is unavailable

Use Kalibr to measure intrinsics and stereo extrinsics for the images Capture Service publishes. Record synchronized stereo frames of an Aprilgrid in a ROS bag, keeping the runtime resolution, orientation, camera order, and any cropping or rectification. Run `kalibr_calibrate_cameras`. For a fisheye KB4 profile, use `pinhole-equi` for each camera. [Kalibr stereo calibration](https://github.com/ethz-asl/kalibr/wiki/multiple-camera-calibration) · [Aprilgrid setup](https://github.com/ethz-asl/kalibr/wiki/calibration-targets)

For VIO, also record the stereo images and IMU samples on a common time base while moving the device in front of the Aprilgrid. Supply the stereo `camchain.yaml` and the IMU rate and noise parameters in `imu.yaml` to `kalibr_calibrate_imu_camera` to estimate the camera-to-IMU transforms and time offset. Stereo VO only needs the camera calibration. [Kalibr camera–IMU calibration](https://github.com/ethz-asl/kalibr/wiki/camera-imu-calibration)

Convert the resulting Kalibr YAML to the Basalt JSON used by XR Gate. The shared converter maps `pinhole-equi` to `kb4` and provides a `--no-imu` option for stereo VO. [XR Gate calibration guide](../calibration/common/linux/README.md)

## Optional: add display driver profiles

The PICO 4 Ultra integration above sends camera and IMU data to the host. It uses the `generic` SteamVR and Monado profiles for desktop testing. For a headset or glasses that the host can render to, add device-specific profiles using [XREAL Air 2 Ultra](../devices/xreal_ultra/xreal_ultra.env) as the example.

| Runtime | Files to add | How to select the profile |
| --- | --- | --- |
| SteamVR (OpenVR) | `drivers/openvr_driver/devices/<device>/settings/default.vrsettings` for device identity and `display.yaml` alongside `settings/` for display and optics. [XREAL display profile](../drivers/openvr_driver/devices/xreal_ultra/display.yaml) | Set `XR_OPENVR_DEVICE` to the device ID and select the package for the target refresh rate and display mode. |
| Monado (OpenXR) | `drivers/monado_driver/profiles/<device>.env` for device defaults and a sibling `<device>.yaml` for display and optics. [XREAL display profile](../drivers/monado_driver/profiles/xreal_ultra.yaml) | Set `XR_MONADO_DEVICE` to the device ID. |

Set the display resolution, per-eye dimensions and layout, refresh rate, rotation, IPD, and per-eye FOV from the device's display and optics. Build the matching packages with `drivers/build_profiles.sh` and verify on the physical display that each eye receives the correct image and head motion matches the runtime pose. [Driver builds and package layout](../drivers/DEVICE_PACKAGES.md)

If the display is only reachable through a streaming client, it also needs a render-to-headset video path. The XRCI camera input carries frames from the device to XR Gate.
