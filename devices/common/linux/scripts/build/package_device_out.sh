#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
if [[ -n "${XR_DEVICE_OUT_ENV:-}" ]]; then
  # shellcheck source=/dev/null
  source "$XR_DEVICE_OUT_ENV"
else
  # shellcheck source=/dev/null
  source "$SCRIPT_DIR/device_out_env.sh"
fi

log() { echo "[package_device_out:${XR_TARGET_DEVICE}] $*" >&2; }
fatal() { echo "[package_device_out:${XR_TARGET_DEVICE}][ERROR] $*" >&2; exit 1; }

copy_dir() {
  local src="$1"
  local dst="$2"
  if [[ ! -e "$src" ]]; then
    log "skip missing: $src"
    return 0
  fi
  mkdir -p "$(dirname "$dst")"
  if [[ -d "$dst" ]]; then
    local src_real dst_real
    src_real="$(readlink -f "$src")"
    dst_real="$(readlink -f "$dst")"
    if [[ "$src_real" == "$dst_real" ]]; then
      log "already in place: $dst"
      return 0
    fi
  fi
  rm -rf "$dst"
  cp -a "$src" "$dst"
}

copy_file() {
  local src="$1"
  local dst="$2"
  if [[ ! -f "$src" ]]; then
    log "skip missing file: $src"
    return 0
  fi
  mkdir -p "$(dirname "$dst")"
  cp -a "$src" "$dst"
}

copy_if_exists() {
  local src="$1"
  local dst="$2"
  if [[ -d "$src" ]]; then
    copy_dir "$src" "$dst"
  elif [[ -f "$src" ]]; then
    copy_file "$src" "$dst"
  else
    log "skip missing: $src"
  fi
}

copy_device_bundle_for() {
  local target="$1"
  local src="$XR_ROOT_PROJECT/devices/$target"
  local dst="$XR_OUT_ROOT/devices/$target"
  if [[ ! -d "$src" ]]; then
    fatal "configured runtime profile bundle not found: $src"
  fi
  mkdir -p "$dst"
  rsync -a --delete \
    --exclude='/linux/scripts/install_*_out.sh' \
    --exclude='/linux/scripts/package_*_out.sh' \
    --exclude='/linux/scripts/*_out_env.sh' \
    --exclude='/linux/scripts/run_*_act_build.sh' \
    --exclude='/linux/scripts/unpack_*.sh' \
    --exclude='/linux/scripts/build_*_components.sh' \
    --exclude='/linux/scripts/package_*_components.sh' \
    --exclude='__pycache__/' \
    --exclude='*.pyc' \
    --exclude='*.pyo' \
    "$src/" "$dst/"
  # Keep gesture calibration beside the selected device's hand transform. A
  # device-specific profile takes precedence over the shared default profile.
  local runtime_configs="$dst/configs/xr_runtime_adapter"
  if [[ -f "$runtime_configs/xr_21_joint_hand_viewer_verified.json" &&
        ! -f "$runtime_configs/emulation-controller.json" ]]; then
    copy_file "$XR_ROOT_PROJECT/runtime_adapters/xr_runtime_adapter/configs/emulation-controller.json" \
      "$runtime_configs/emulation-controller.json"
  fi
}

copy_device_bundles() {
  local target
  local targets="${XR_PACKAGE_DEVICE_TARGETS:-$XR_TARGET_DEVICE}"
  [[ -n "$targets" ]] || fatal "XR_PACKAGE_DEVICE_TARGETS is empty"
  for target in $targets; do
    copy_device_bundle_for "$target"
  done
}

copy_common_device_bundle() {
  local src="$XR_ROOT_PROJECT/devices/common"
  local dst="$XR_OUT_ROOT/devices/common"
  if [[ ! -d "$src" ]]; then
    fatal "common device runtime not found: $src"
  fi
  mkdir -p "$dst"
  rsync -a --delete \
    --exclude='/linux/scripts/build/' \
    --exclude='/linux/scripts/ci/' \
    --exclude='/linux/scripts/release/' \
    --exclude='__pycache__/' \
    --exclude='*.pyc' \
    --exclude='*.pyo' \
    "$src/" "$dst/"
}

write_monado_openxr_runtime_manifest() {
  local monado_bin_dir openxr_lib manifest env_script
  local monado_dirs=()
  shopt -s nullglob
  monado_dirs=("$XR_OUT_BIN_ROOT"/drivers/*/monado_driver)
  shopt -u nullglob
  for monado_bin_dir in "${monado_dirs[@]}"; do
    openxr_lib="$monado_bin_dir/libopenxr_monado.so"
    [[ -e "$openxr_lib" ]] || continue
    manifest="$monado_bin_dir/openxr_monado_xrgate.json"
    env_script="$monado_bin_dir/openxr_runtime_env.sh"
    cat > "$manifest" <<'EOF'
{
  "file_format_version": "1.0.0",
  "runtime": {"name": "XR Gate Monado", "library_path": "./libopenxr_monado.so"}
}
EOF
    if [[ ! -f "$env_script" ]]; then
      cat > "$env_script" <<'EOF'
#!/usr/bin/env bash
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export XR_RUNTIME_JSON="$SCRIPT_DIR/openxr_monado_xrgate.json"
echo "XR_RUNTIME_JSON=$XR_RUNTIME_JSON"
EOF
      chmod 0755 "$env_script"
    fi
    log "wrote Monado OpenXR runtime manifest: $manifest"
  done
}

copy_runtime_py_dir() {
  local src="$1"
  local dst="$2"
  if [[ ! -d "$src" ]]; then
    log "skip missing python dir: $src"
    return 0
  fi
  mkdir -p "$dst"
  rsync -a --delete \
    --exclude='__pycache__/' \
    --exclude='*.pyc' \
    --exclude='*.pyo' \
    --exclude='.pytest_cache/' \
    --exclude='.mypy_cache/' \
    --exclude='.ruff_cache/' \
    --exclude='.git/' \
    "$src/" "$dst/"
}

copy_runtime_file() {
  copy_file "$1" "$2"
  chmod +x "$2" 2>/dev/null || true
}


write_python_runtime_env() {
  mkdir -p "$XR_OUT_BIN_ROOT/python-runtime"
  cat > "$XR_OUT_BIN_ROOT/python-runtime/env.sh" <<'PYENV'
#!/usr/bin/env bash
# Source this file to use the package-local thin Python runtime.
# The venv is intentionally created with --system-site-packages and should not
# contain heavy native packages such as OpenCV, PyGObject, GStreamer bindings or
# NumPy. Those are provided by the target system through apt.
set -euo pipefail
XR_PY_ENV_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
XR_PACKAGE_ROOT="$(cd "$XR_PY_ENV_DIR/../.." && pwd)"
export XR_ROOT_PROJECT="${XR_ROOT_PROJECT:-$XR_PACKAGE_ROOT}"
export ROOT_PROJECT="${ROOT_PROJECT:-$XR_ROOT_PROJECT}"
export XR_BIN_ROOT="${XR_BIN_ROOT:-$XR_PACKAGE_ROOT/bin}"
export XR_PYTHON_ROOT="${XR_PYTHON_ROOT:-$XR_BIN_ROOT/python}"
export XR_PYTHON_RUNTIME_ROOT="${XR_PYTHON_RUNTIME_ROOT:-$XR_BIN_ROOT/python-runtime}"
export XR_PYTHON_VENV="${XR_PYTHON_VENV:-$XR_PYTHON_RUNTIME_ROOT/venv}"
if [[ "${XR_PACKAGE_ALLOW_PYTHON_OVERRIDE:-0}" == "1" && -n "${PYTHON:-}" ]]; then
  export PYTHON
else
  export PYTHON="$XR_PYTHON_VENV/bin/python"
fi
export PYTHONPATH="$XR_PYTHON_ROOT:$XR_PYTHON_ROOT/xr_client:$XR_PYTHON_ROOT/tools:${PYTHONPATH:-}"
PYENV
  chmod +x "$XR_OUT_BIN_ROOT/python-runtime/env.sh"
}

prepare_python_runtime() {
  local enabled="${XR_PACKAGE_PYTHON_RUNTIME:-1}"
  if [[ "$enabled" != "1" ]]; then
    log "skip package-local Python runtime: XR_PACKAGE_PYTHON_RUNTIME=$enabled"
    return 0
  fi

  local python_bin="${XR_PACKAGE_PYTHON_BIN:-python3}"
  local venv_dir="${XR_OUT_PYTHON_VENV:-$XR_OUT_BIN_ROOT/python-runtime/venv}"
  mkdir -p "$(dirname "$venv_dir")"

  if [[ ! -x "$venv_dir/bin/python" ]]; then
    log "creating thin package-local Python venv: $venv_dir"
    "$python_bin" -m venv --system-site-packages "$venv_dir"
  else
    log "using existing package-local Python venv: $venv_dir"
  fi

  write_python_runtime_env

  cat > "$XR_OUT_BIN_ROOT/python-runtime/check_python_runtime.sh" <<'PYCHECK'
#!/usr/bin/env bash
set -euo pipefail
RUNTIME_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
source "$RUNTIME_DIR/env.sh"

if [[ ! -x "$PYTHON" ]]; then
  echo "[check_python_runtime][ERROR] package Python not found: $PYTHON" >&2
  exit 1
fi

"$PYTHON" - <<'PY'
import importlib
import sys

print("python:", sys.executable)
print("version:", sys.version.split()[0])

# Required for packaged runtime Python tools after legacy Python capture_service removal.
# Native capture_service_cpp/xr_video do not require Python HID, PyGObject or GStreamer.
# yaml is used by xr_client startup rules, runtime_debug_viewer and calibration helpers.
required = ("yaml", "numpy", "cv2")
failed = []
for name in required:
    try:
        importlib.import_module(name)
        print(f"import {name}: OK")
    except Exception as exc:
        print(f"import {name}: FAIL: {exc}")
        failed.append(name)

if failed:
    raise SystemExit("missing required Python runtime modules: " + ", ".join(failed))
PY
PYCHECK
  chmod +x "$XR_OUT_BIN_ROOT/python-runtime/check_python_runtime.sh"
}


package_include_xrizer_helpers() {
  local mode="${XR_PACKAGE_INCLUDE_XRIZER_HELPERS:-auto}"
  case "$mode" in
    1|true|yes|on) return 0 ;;
    0|false|no|off) return 1 ;;
    auto)
      [[ -d "$XR_OUT_BIN_ROOT/drivers/xrizer" ]]
      return $?
      ;;
    *)
      fatal "unsupported XR_PACKAGE_INCLUDE_XRIZER_HELPERS=$mode; expected auto, 0 or 1"
      ;;
  esac
}

package_project_legal_files() {
  [[ -f "$XR_ROOT_PROJECT/LICENSE" ]] || fatal "project LICENSE not found: $XR_ROOT_PROJECT/LICENSE"
  [[ -d "$XR_ROOT_PROJECT/LICENSES" ]] || fatal "project LICENSES directory not found: $XR_ROOT_PROJECT/LICENSES"
  [[ -f "$XR_ROOT_PROJECT/THIRD_PARTY_NOTICES.md" ]] || fatal "project THIRD_PARTY_NOTICES.md not found: $XR_ROOT_PROJECT/THIRD_PARTY_NOTICES.md"

  copy_file "$XR_ROOT_PROJECT/LICENSE" "$XR_OUT_ROOT/LICENSE"
  copy_dir "$XR_ROOT_PROJECT/LICENSES" "$XR_OUT_ROOT/LICENSES"
  # Keep the historical path because package sanity checks and downstream
  # consumers already reference LICENSES/MIT.txt. The descriptive alias makes
  # it clear that MIT applies to original XR Gate code, not all bundled files.
  copy_file "$XR_ROOT_PROJECT/LICENSE" "$XR_OUT_ROOT/LICENSES/MIT.txt"
  copy_file "$XR_ROOT_PROJECT/LICENSE" "$XR_OUT_ROOT/LICENSES/XR-Gate-MIT.txt"
  copy_file "$XR_ROOT_PROJECT/THIRD_PARTY_NOTICES.md" "$XR_OUT_ROOT/THIRD_PARTY_NOTICES.md"
}

package_component_legal_files() {
  local legal_dir
  local relative
  local component_dst
  local found=0

  mkdir -p "$XR_OUT_ROOT/LICENSES/components"

  # Install/build scripts place exact upstream legal material next to their
  # binaries under a lowercase licenses/ directory. Mirror each bundle into one
  # predictable top-level location without removing the component-local copy.
  while IFS= read -r -d '' legal_dir; do
    relative="${legal_dir#"$XR_OUT_BIN_ROOT/"}"
    relative="${relative%/licenses}"
    component_dst="$XR_OUT_ROOT/LICENSES/components/$relative"
    copy_dir "$legal_dir" "$component_dst"
    found=1
  done < <(find "$XR_OUT_BIN_ROOT" -type d -name licenses -print0 2>/dev/null)

  # ONNX Runtime release archives place legal files at the archive root rather
  # than under licenses/. Require both the project license and the complete
  # generated third-party notice whenever libonnxruntime is redistributed.
  local ort_root ort_license ort_notices candidate
  for ort_root in "$XR_OUT_BIN_ROOT"/onnxruntime/onnxruntime-*; do
    [[ -e "$ort_root/lib/libonnxruntime.so" ]] || continue
    ort_license=""
    ort_notices=""
    for candidate in "$ort_root/LICENSE" "$ort_root/LICENSE.txt"; do
      [[ -f "$candidate" ]] && { ort_license="$candidate"; break; }
    done
    for candidate in "$ort_root/ThirdPartyNotices.txt" "$ort_root/THIRD_PARTY_NOTICES.txt"; do
      [[ -f "$candidate" ]] && { ort_notices="$candidate"; break; }
    done
    [[ -n "$ort_license" ]] || fatal "ONNX Runtime is present without upstream LICENSE under: $ort_root"
    [[ -n "$ort_notices" ]] || fatal "ONNX Runtime is present without ThirdPartyNotices.txt under: $ort_root"
    component_dst="$XR_OUT_ROOT/LICENSES/components/onnxruntime/${ort_root##*/}"
    copy_file "$ort_license" "$component_dst/LICENSE.txt"
    copy_file "$ort_notices" "$component_dst/ThirdPartyNotices.txt"
    cat > "$component_dst/SOURCE_INFO.txt" <<EOF_ORT_INFO
Component: ONNX Runtime
Packaged path: ${ort_root#"$XR_OUT_ROOT/"}
License: MIT plus upstream ThirdPartyNotices.txt
EOF_ORT_INFO
    found=1
  done

  # Fail closed for the main redistributed binaries. A partial package may omit
  # a component entirely, but a present binary must have its exact build-time
  # legal bundle.
  if [[ -x "$XR_OUT_BIN_ROOT/backends/basalt_vio/capture_basalt_backend" ]]; then
    [[ -f "$XR_OUT_BIN_ROOT/backends/basalt_vio/licenses/Basalt-LICENSE.txt" ]] || \
      fatal "Basalt binary is present without Basalt license bundle"
  fi
  if [[ -f "$XR_OUT_BIN_ROOT/backends/mercury_hand_tracking/libxr_mercury_runtime.so" ]]; then
    [[ -d "$XR_OUT_BIN_ROOT/backends/mercury_hand_tracking/licenses/monado/LICENSES" ]] || \
      fatal "Mercury runtime is present without Monado license bundle"
  fi
  local monado_dir
  while IFS= read -r monado_dir; do
    if [[ -x "$monado_dir/monado-service" || -e "$monado_dir/libopenxr_monado.so" ]]; then
      [[ -d "$monado_dir/licenses/monado/LICENSES" ]] || \
        fatal "Monado runtime is present without Monado license bundle: $monado_dir"
    fi
  done < <(find "$XR_OUT_BIN_ROOT/drivers" -mindepth 2 -maxdepth 2 -type d -name monado_driver 2>/dev/null || true)

  if [[ "$found" == "0" ]]; then
    log "no component-local legal bundles found (partial/source-only package)"
  else
    log "packaged component license bundles under LICENSES/components"
  fi
}

package_system_dependency_notices() {
  local notices_root="$XR_OUT_ROOT/LICENSES/system-packages"
  local manifest="$notices_root/MANIFEST.tsv"
  local package
  local copyright_file
  local found=0

  # These Ubuntu/Debian packages provide headers or libraries used by XR Gate
  # binaries. Header-only/template code can be compiled into the executables,
  # while shared libraries are normally installed separately by the runtime
  # dependency installer. Preserve the exact distro copyright metadata from the
  # build environment instead of guessing versions or reducing multi-license
  # packages to one generic license name.
  local packages=(
    nlohmann-json3-dev
    libcli11-dev
    libeigen3-dev
    libopencv-dev
    libceres-dev
    libcjson-dev
    libjson-c-dev
    libhidapi-dev
    libusb-1.0-0-dev
    libtbb-dev
    libvulkan-dev
    glslang-dev
    libssl-dev
    libudev-dev
    libsystemd-dev
    libdbus-1-dev
    libwayland-dev
    libxkbcommon-dev
    libx11-dev
    libxrandr-dev
    libxext-dev
    libxfixes-dev
    libxxf86vm-dev
    libxinerama-dev
    libgl1-mesa-dev
    libegl1-mesa-dev
  )

  rm -rf "$notices_root"
  mkdir -p "$notices_root"
  printf 'package\tversion\tarchitecture\tcopyright_file\n' > "$manifest"

  if ! command -v dpkg-query >/dev/null 2>&1; then
    log "dpkg-query not available; skip distro package notices"
    return 0
  fi

  for package in "${packages[@]}"; do
    if ! dpkg-query -W -f='${Status}' "$package" 2>/dev/null | grep -q '^install ok installed$'; then
      continue
    fi
    copyright_file="/usr/share/doc/$package/copyright"
    if [[ ! -f "$copyright_file" ]]; then
      log "installed package has no readable copyright file: $package"
      continue
    fi
    mkdir -p "$notices_root/$package"
    copy_file "$copyright_file" "$notices_root/$package/copyright"
    dpkg-query -W -f='${binary:Package}\t${Version}\t${Architecture}\t/usr/share/doc/${binary:Package}/copyright\n' \
      "$package" >> "$manifest"
    found=1
  done

  if [[ "$found" == "0" ]]; then
    rm -rf "$notices_root"
    log "no distro dependency copyright files found (artifact-only or non-Debian package build)"
  else
    log "packaged distro dependency notices: $manifest"
  fi
}

package_xrizer_compliance_files() {
  local xrizer_dir="$XR_OUT_BIN_ROOT/drivers/xrizer"
  local source_archive
  local source_archive_name

  if [[ ! -d "$xrizer_dir" ]]; then
    rm -f "$XR_OUT_ROOT/LICENSES/GPL-3.0-or-later.txt"
    rm -rf "$XR_OUT_ROOT/SOURCES/xrizer"
    return 0
  fi

  [[ -f "$xrizer_dir/LICENSE.GPL-3.0-or-later" ]] || \
    fatal "xrizer binary is present without GPL license: $xrizer_dir/LICENSE.GPL-3.0-or-later"
  [[ -f "$xrizer_dir/SOURCE.txt" ]] || \
    fatal "xrizer binary is present without source metadata: $xrizer_dir/SOURCE.txt"
  [[ -f "$xrizer_dir/SHA256SUMS.txt" ]] || \
    fatal "xrizer binary is present without compliance checksums: $xrizer_dir/SHA256SUMS.txt"
  [[ -d "$xrizer_dir/source" ]] || \
    fatal "xrizer binary is present without Corresponding Source directory: $xrizer_dir/source"

  source_archive="$(find "$xrizer_dir/source" -maxdepth 1 -type f \
    -name 'xrizer-corresponding-source-*.tar.gz' -print -quit)"
  [[ -n "$source_archive" && -f "$source_archive" ]] || \
    fatal "xrizer binary is present without Corresponding Source archive under $xrizer_dir/source"
  source_archive_name="$(basename "$source_archive")"

  copy_file \
    "$xrizer_dir/LICENSE.GPL-3.0-or-later" \
    "$XR_OUT_ROOT/LICENSES/GPL-3.0-or-later.txt"
  copy_dir "$xrizer_dir/source" "$XR_OUT_ROOT/SOURCES/xrizer"

  # Keep one canonical source archive in the package. The component-local path
  # remains valid through a relative symlink, so SOURCE.txt and SHA256SUMS.txt
  # produced by install_xrizer.sh continue to work without doubling archive size.
  rm -rf "$xrizer_dir/source"
  ln -s ../../../SOURCES/xrizer "$xrizer_dir/source"

  sed \
    "s#Corresponding Source archive: source/#Corresponding Source archive: #" \
    "$xrizer_dir/SOURCE.txt" > "$XR_OUT_ROOT/SOURCES/xrizer/SOURCE.txt"
  cat >> "$XR_OUT_ROOT/SOURCES/xrizer/SOURCE.txt" <<EOF_SOURCE_LOCATIONS
Packaged GPL license: ../../LICENSES/GPL-3.0-or-later.txt
Packaged Corresponding Source: $source_archive_name
Component-local source path: ../../bin/drivers/xrizer/source/$source_archive_name
EOF_SOURCE_LOCATIONS

  (
    cd "$XR_OUT_ROOT"
    sha256sum \
      "LICENSES/GPL-3.0-or-later.txt" \
      "SOURCES/xrizer/$source_archive_name" \
      > "SOURCES/xrizer/SHA256SUMS.txt"
  )

  log "packaged xrizer GPL license and Corresponding Source"
}

copy_runtime_scripts() {
  # Only underlying component launchers called by devices/common wrappers
  # are copied here. Build/install scripts, CMake files and source trees stay out
  # of the deploy package.
  copy_runtime_file \
    "$XR_ROOT_PROJECT/capture_service_cpp/scripts/linux/start_capture_service_cpp.sh" \
    "$XR_OUT_BIN_ROOT/scripts/capture_service_cpp/start_capture_service_cpp.sh"

  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/basalt_vio/scripts/linux/start_basalt.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/basalt_vio/start_basalt.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/imu_3dof/scripts/linux/start_imu_3dof_backend.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/imu_3dof/start_imu_3dof_backend.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/mercury_hand_tracking/scripts/linux/start_hand_tracking.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/mercury_hand_tracking/start_hand_tracking.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/frame_body_tracking/scripts/linux/start_frame_body_tracking.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/frame_body_tracking/start_frame_body_tracking.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/mercury_hand_tracking/scripts/linux/download_mercury_models.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/mercury_hand_tracking/download_mercury_models.sh"
  copy_runtime_file \
    "$SCRIPT_DIR/dependency_policy.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/mercury_hand_tracking/dependency_policy.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/xr_video/scripts/linux/start_xr_video_backend.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/xr_video/start_xr_video_backend.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/xr_video/scripts/linux/start_xr_video_backend_tcp.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/xr_video/start_xr_video_backend_tcp.sh"

  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/xr_spatial/scripts/linux/start_xr_spatial_shm.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/xr_spatial/start_xr_spatial_shm.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/xr_spatial/scripts/linux/start_xr_spatial_tcp.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/xr_spatial/start_xr_spatial_tcp.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/xr_spatial/scripts/linux/start_xr_spatial_scan.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/xr_spatial/start_xr_spatial_scan.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/backends/xr_spatial/scripts/linux/xr_spatial_profile.sh" \
    "$XR_OUT_BIN_ROOT/scripts/backends/xr_spatial/xr_spatial_profile.sh"

  # Runtime launchers live under bin/scripts/backends/<backend>, outside the
  # source tree and outside each backend's portable install bundle. Keep the
  # shared profile resolver next to every launcher that sources it so packaged
  # runs do not depend on backends/common being present as source code.
  local capture_profile_helper="$XR_ROOT_PROJECT/backends/common/scripts/linux/capture_profile.sh"
  local profile_backend
  for profile_backend in \
    basalt_vio \
    imu_3dof \
    mercury_hand_tracking \
    xr_video \
    xr_spatial
  do
    copy_runtime_file \
      "$capture_profile_helper" \
      "$XR_OUT_BIN_ROOT/scripts/backends/$profile_backend/capture_profile.sh"
  done

  copy_runtime_file \
    "$XR_ROOT_PROJECT/runtime_adapters/xr_runtime_adapter/scripts/linux/start_xr_runtime_adapter_shm.sh" \
    "$XR_OUT_BIN_ROOT/scripts/runtime_adapters/xr_runtime_adapter/start_xr_runtime_adapter_shm.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/override_controller/scripts/linux/start_override_controller.sh" \
    "$XR_OUT_BIN_ROOT/scripts/override_controller/start_override_controller.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/override_controller/scripts/linux/bluetooth_controllers.py" \
    "$XR_OUT_BIN_ROOT/scripts/override_controller/bluetooth_controllers.py"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/override_controller/scripts/linux/select_bluetooth_adapter.py" \
    "$XR_OUT_BIN_ROOT/scripts/override_controller/select_bluetooth_adapter.py"

  copy_runtime_file \
    "$XR_ROOT_PROJECT/bridges/scripts/linux/start_capture_net_bridge.sh" \
    "$XR_OUT_BIN_ROOT/scripts/bridges/start_capture_net_bridge.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/bridges/scripts/linux/start_tracking_udp_bridge.sh" \
    "$XR_OUT_BIN_ROOT/scripts/bridges/start_tracking_udp_bridge.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/bridges/scripts/linux/start_tracking_udp_debug_receiver.sh" \
    "$XR_OUT_BIN_ROOT/scripts/bridges/start_tracking_udp_debug_receiver.sh"

  copy_runtime_file \
    "$XR_ROOT_PROJECT/drivers/openvr_driver/scripts/register_driver.sh" \
    "$XR_OUT_BIN_ROOT/scripts/drivers/openvr_driver/register_driver.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/drivers/steam_vr/scripts/linux/start_openvr.py" \
    "$XR_OUT_BIN_ROOT/scripts/drivers/steam_vr/start_openvr.py"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/drivers/steam_vr/scripts/linux/configure_openvr_display.py" \
    "$XR_OUT_BIN_ROOT/scripts/drivers/steam_vr/configure_openvr_display.py"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/drivers/steam_vr/scripts/linux/move_openvr_window.sh" \
    "$XR_OUT_BIN_ROOT/scripts/drivers/steam_vr/move_openvr_window.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/drivers/steam_vr/scripts/linux/start_openvr_dgpu_direct.sh" \
    "$XR_OUT_BIN_ROOT/scripts/drivers/steam_vr/start_openvr_dgpu_direct.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/drivers/steam_vr/scripts/linux/start_openvr_dgpu_direct_60.sh" \
    "$XR_OUT_BIN_ROOT/scripts/drivers/steam_vr/start_openvr_dgpu_direct_60.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/drivers/monado_driver/scripts/linux/start.sh" \
    "$XR_OUT_BIN_ROOT/scripts/drivers/monado_driver/start.sh"
  if package_include_xrizer_helpers; then
    copy_runtime_file \
      "$XR_ROOT_PROJECT/drivers/xrizer/scripts/linux/register_xrizer_openvrpaths.sh" \
      "$XR_OUT_BIN_ROOT/scripts/drivers/xrizer/register_xrizer_openvrpaths.sh"
    copy_runtime_file \
      "$XR_ROOT_PROJECT/drivers/xrizer/scripts/linux/start_openvr_app_via_monado.sh" \
      "$XR_OUT_BIN_ROOT/scripts/drivers/xrizer/start_openvr_app_via_monado.sh"
    copy_runtime_file \
      "$XR_ROOT_PROJECT/drivers/xrizer/scripts/linux/collect_xrizer_logs.sh" \
      "$XR_OUT_BIN_ROOT/scripts/drivers/xrizer/collect_xrizer_logs.sh"
  else
    log "skip xrizer helper scripts: xrizer binary package not present"
  fi

  copy_runtime_file \
    "$XR_ROOT_PROJECT/apps/steamvr/video_overlay/scripts/linux/start_steamvr_video_overlay.sh" \
    "$XR_OUT_BIN_ROOT/scripts/apps/steamvr/video_overlay/start_steamvr_video_overlay.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/apps/steamvr/spatial_overlay/scripts/linux/start_xr_steamvr_spatial_overlay.sh" \
    "$XR_OUT_BIN_ROOT/scripts/apps/steamvr/spatial_overlay/start_xr_steamvr_spatial_overlay.sh"
  copy_runtime_file \
    "$XR_ROOT_PROJECT/apps/steamvr/spatial_scene/scripts/linux/start_xr_steamvr_spatial_scene.sh" \
    "$XR_OUT_BIN_ROOT/scripts/apps/steamvr/spatial_scene/start_xr_steamvr_spatial_scene.sh"
}

copy_capture_client_runtime() {
  local src="$XR_ROOT_PROJECT/capture_client"
  if [[ ! -d "$src" ]]; then
    fatal "root capture_client package not found: $src"
  fi
  copy_runtime_py_dir "$src" "$XR_OUT_BIN_ROOT/python/capture_client"
}

copy_tools_runtime() {
  copy_runtime_file "$XR_ROOT_PROJECT/tools/xr_app_client.py" "$XR_OUT_BIN_ROOT/python/tools/xr_app_client.py"
  copy_runtime_file "$XR_ROOT_PROJECT/tools/xr_video_tcp_client.py" "$XR_OUT_BIN_ROOT/python/tools/xr_video_tcp_client.py"
  copy_file "$XR_ROOT_PROJECT/tools/xr_startup_gate.py" "$XR_OUT_BIN_ROOT/python/tools/xr_startup_gate.py"
  copy_file \
    "$XR_ROOT_PROJECT/runtime_adapters/xr_runtime_adapter/tools/calibrate_hmd_orientation_offset.py" \
    "$XR_OUT_BIN_ROOT/python/tools/calibrate_hmd_orientation_offset.py"
  copy_file "$XR_ROOT_PROJECT/tools/xr_runtime_gesture_watch_debug.py" "$XR_OUT_BIN_ROOT/python/tools/xr_runtime_gesture_watch_debug.py"
  copy_runtime_file "$XR_ROOT_PROJECT/runtime_adapters/xr_runtime_adapter/tools/record_emulation_hands.py" "$XR_OUT_BIN_ROOT/python/tools/record_emulation_hands.py"
  copy_runtime_file "$XR_ROOT_PROJECT/runtime_adapters/xr_runtime_adapter/tools/xr_gate_gesture_debug.py" "$XR_OUT_BIN_ROOT/python/tools/xr_gate_gesture_debug.py"
  copy_file "$XR_ROOT_PROJECT/runtime_adapters/xr_runtime_adapter/docs/emulation_controller.ru.md" "$XR_OUT_ROOT/EMULATION_CONTROLLER.ru.md"
  copy_file "$XR_ROOT_PROJECT/tools/debug/view_capture_service_shm.py" "$XR_OUT_BIN_ROOT/python/tools/debug/view_capture_service_shm.py"
  copy_runtime_py_dir "$XR_ROOT_PROJECT/tools/runtime_debug_viewer" "$XR_OUT_BIN_ROOT/python/tools/runtime_debug_viewer"
}


write_root_launcher() {
  local name="$1"
  local target="$2"
  cat > "$XR_OUT_ROOT/$name" <<EOF_LAUNCHER
#!/usr/bin/env bash
set -euo pipefail
PACKAGE_ROOT="\$(cd "\$(dirname "\${BASH_SOURCE[0]}")" && pwd)"
exec "\$PACKAGE_ROOT/$target" "\$@"
EOF_LAUNCHER
  chmod +x "$XR_OUT_ROOT/$name"
}

write_app_launchers() {
  write_root_launcher "run_app_client.sh" "bin/python/tools/xr_app_client.py"
  write_root_launcher "run_video_tcp_client.sh" "bin/python/tools/xr_video_tcp_client.py"
  write_root_launcher "calibrate_hmd_orientation_offset.sh" "bin/python/tools/calibrate_hmd_orientation_offset.py"
  write_root_launcher "record_emulation_hands.sh" "bin/python/tools/record_emulation_hands.py"
  write_root_launcher "gesture_debug.sh" "bin/python/tools/xr_gate_gesture_debug.py"
  write_root_launcher "emulation_tool.sh" "bin/runtime_adapters/xr_runtime_adapter/xr_emulation_tool"
  copy_runtime_file "$XR_ROOT_PROJECT/openvr_helper.sh" "$XR_OUT_ROOT/openvr_helper.sh"
  copy_runtime_file "$XR_ROOT_PROJECT/run_openvr.sh" "$XR_OUT_ROOT/run_openvr.sh"
  copy_runtime_file "$XR_ROOT_PROJECT/add_openvr_mode.py" "$XR_OUT_ROOT/add_openvr_mode.py"
  copy_runtime_file "$XR_ROOT_PROJECT/configure_openvr_display.sh" "$XR_OUT_ROOT/configure_openvr_display.sh"
  write_root_launcher "move_openvr_window.sh" "bin/scripts/drivers/steam_vr/move_openvr_window.sh"
  write_root_launcher "run_openvr_dgpu_direct.sh" "bin/scripts/drivers/steam_vr/start_openvr_dgpu_direct.sh"
  write_root_launcher "run_openvr_dgpu_direct_60.sh" "bin/scripts/drivers/steam_vr/start_openvr_dgpu_direct_60.sh"
  write_root_launcher "download_mercury_models.sh" "devices/common/linux/scripts/mercury_hand_tracking/download_mercury_models.sh"
  write_root_launcher "run_steamvr_video_overlay.sh" "devices/common/linux/scripts/steamvr_video_overlay/start_steamvr_video_overlay.sh"
  write_root_launcher "run_steamvr_spatial_overlay.sh" "devices/common/linux/scripts/steamvr_spatial_overlay/start_xr_steamvr_spatial_overlay.sh"
  write_root_launcher "run_steamvr_spatial_scene.sh" "devices/common/linux/scripts/steamvr_spatial_scene/start_xr_steamvr_spatial_scene.sh"
  if package_include_xrizer_helpers; then
    write_root_launcher "run_xrizer_register.sh" "bin/scripts/drivers/xrizer/register_xrizer_openvrpaths.sh"
    write_root_launcher "run_xrizer_openvr_app_via_monado.sh" "bin/scripts/drivers/xrizer/start_openvr_app_via_monado.sh"
    write_root_launcher "run_xrizer_collect_logs.sh" "bin/scripts/drivers/xrizer/collect_xrizer_logs.sh"
  fi
}


XR_PACKAGE_CLEAN="${XR_PACKAGE_CLEAN:-1}"
XR_PACKAGE_ALLOW_PARTIAL="${XR_PACKAGE_ALLOW_PARTIAL:-0}"
XR_PACKAGE_COPY_CALIBRATION_DATASET="${XR_PACKAGE_COPY_CALIBRATION_DATASET:-0}"
XR_PACKAGE_COPY_DRIVER_RUNTIME="${XR_PACKAGE_COPY_DRIVER_RUNTIME:-1}"

[[ -d "$XR_ROOT_PROJECT" ]] || fatal "XR_ROOT_PROJECT not found: $XR_ROOT_PROJECT"

log "XR_ROOT_PROJECT=$XR_ROOT_PROJECT"
log "XR_OUT_ROOT=$XR_OUT_ROOT"
log "XR_PACKAGE_SOURCE_BIN_ROOT=$XR_PACKAGE_SOURCE_BIN_ROOT"

if [[ "$XR_PACKAGE_CLEAN" == "1" ]]; then
  rm -rf "$XR_OUT_ROOT"
fi
mkdir -p "$XR_OUT_ROOT"

# Runtime binaries/libraries/assets built by install scripts.
if [[ -d "$XR_PACKAGE_SOURCE_BIN_ROOT" ]]; then
  copy_dir "$XR_PACKAGE_SOURCE_BIN_ROOT" "$XR_OUT_BIN_ROOT"
else
  log "source bin root not found yet, creating empty package bin root: $XR_PACKAGE_SOURCE_BIN_ROOT"
  mkdir -p "$XR_OUT_BIN_ROOT"
fi

package_project_legal_files
package_xrizer_compliance_files

# Hardware-neutral launchers plus all configured runtime profile bundles.
copy_common_device_bundle
copy_device_bundles
write_monado_openxr_runtime_manifest

# Runtime Python entrypoints. They are required at runtime, so keep them under
# bin/python instead of creating top-level source-looking folders.
copy_runtime_py_dir "$XR_ROOT_PROJECT/xr_client" "$XR_OUT_BIN_ROOT/python/xr_client"
copy_tools_runtime
copy_capture_client_runtime
copy_runtime_scripts
prepare_python_runtime
write_app_launchers

package_vendor_components_enabled() {
  case "${XR_PACKAGE_VENDOR_COMPONENTS:-${XR_BUILD_VENDOR_COMPONENTS:-1}}" in
    1|true|TRUE|yes|YES|on|ON) return 0 ;;
    *) return 1 ;;
  esac
}

remove_disabled_vendor_outputs() {
  local relative
  for relative in ${XR_VENDOR_PACKAGE_PATHS:-}; do
    case "$relative" in
      ""|/*|*".."*) fatal "unsafe XR_VENDOR_PACKAGE_PATHS entry: $relative" ;;
    esac
    if [[ -e "$XR_OUT_ROOT/$relative" || -L "$XR_OUT_ROOT/$relative" ]]; then
      log "remove disabled/stale vendor output: $relative"
      rm -rf -- "$XR_OUT_ROOT/$relative"
    fi
  done
}

if [[ -n "${XR_DEVICE_PACKAGE_HOOK:-}" ]]; then
  if package_vendor_components_enabled; then
    if [[ ! -x "$XR_DEVICE_PACKAGE_HOOK" ]]; then
      fatal "vendor package hook is not executable: $XR_DEVICE_PACKAGE_HOOK"
    fi
    log "run vendor package hook: $XR_DEVICE_PACKAGE_HOOK"
    "$XR_DEVICE_PACKAGE_HOOK"
  else
    log "skip vendor package hook: XR_PACKAGE_VENDOR_COMPONENTS=${XR_PACKAGE_VENDOR_COMPONENTS:-0}"
    remove_disabled_vendor_outputs
  fi
elif ! package_vendor_components_enabled; then
  remove_disabled_vendor_outputs
fi

# Optional driver runtime metadata/resources. Do not copy driver source trees.
if [[ "$XR_PACKAGE_COPY_DRIVER_RUNTIME" == "1" ]]; then
  # OpenVR driver packages are frequency/mode-specific. The built package content
  # is copied above from XR_PACKAGE_SOURCE_BIN_ROOT; here we add only the runtime
  # registration helper next to each existing variant. Avoid recreating the old
  # generic bin/drivers/openvr_driver package because SteamVR should register
  # exactly one selected variant.
  shopt -s nullglob
  openvr_variant_dirs=("$XR_OUT_BIN_ROOT"/drivers/*/openvr_driver_*HZ*)
  shopt -u nullglob
  for variant_dir in "${openvr_variant_dirs[@]}"; do
    if [[ -d "$variant_dir/xr_tracking" ]]; then
      copy_runtime_file \
        "$XR_ROOT_PROJECT/drivers/openvr_driver/scripts/register_driver.sh" \
        "$variant_dir/scripts/register_driver.sh"
    fi
  done
  rm -rf "$XR_OUT_BIN_ROOT/drivers/openvr_driver"

  shopt -s nullglob
  monado_variant_dirs=("$XR_OUT_BIN_ROOT"/drivers/*/monado_driver)
  shopt -u nullglob
  for variant_dir in "${monado_variant_dirs[@]}"; do
    copy_runtime_file "$XR_ROOT_PROJECT/drivers/monado_driver/scripts/linux/start.sh" "$variant_dir/start.sh"
  done
fi

# Optional full calibration tree. The target device bundle already contains its selected
# calibration/config subset; copy the full tree only when requested.
if [[ "$XR_PACKAGE_COPY_CALIBRATION_DATASET" == "1" ]]; then
  copy_if_exists "$XR_ROOT_PROJECT/calibration_dataset" "$XR_OUT_ROOT/calibration_dataset"
fi

# Collect legal material only after all vendor hooks, optional runtime metadata,
# and stale-driver cleanup have finished. This prevents stale component notices
# and includes legal bundles added late by device-specific packaging hooks.
package_component_legal_files
package_system_dependency_notices

# Only runtime ELF files are shipped, without debug data or build-time SDKs.
native_finalize_args=("$XR_OUT_ROOT")
if [[ "${XR_USE_BUNDLED_OPENCV:-1}" == "1" ]]; then
  native_finalize_args+=(--require-static-opencv)
fi
python3 "$SCRIPT_DIR/finalize_native_package.py" "${native_finalize_args[@]}"
if [[ -n "${XR_CPU_TARGET:-}" ]]; then
  printf '%s\n' "$XR_CPU_TARGET" > "$XR_OUT_ROOT/BUILD_CPU_TARGET"
  [[ -f "${XR_CPU_PROFILE_FILE:-}" ]] || fatal "CPU profile metadata is missing"
  cp "$XR_CPU_PROFILE_FILE" "$XR_OUT_ROOT/BUILD_CPU_PROFILE.json"
fi
if [[ -n "${XR_OPENCV_PREFIX:-}" && -f "$XR_OPENCV_PREFIX/XR_BUILD_ID" ]]; then
  printf '%s\n' 'static-4.10.0' > "$XR_OUT_ROOT/BUILD_OPENCV_LINKAGE"
fi

# The old Python/GStreamer capture_service was removed from the core package.
# Runtime Python now consists of standalone capture_client, xr_client and tools.

find "$XR_OUT_ROOT" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "$XR_OUT_ROOT" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete

cat > "$XR_OUT_ROOT/run_xr_client.sh" <<'EOF_RUNNER'
#!/usr/bin/env bash
set -euo pipefail
PACKAGE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY_RUNTIME_ENV="$PACKAGE_ROOT/bin/python-runtime/env.sh"
if [[ ! -f "$PY_RUNTIME_ENV" ]]; then
  echo "[run_xr_client][ERROR] package Python runtime env not found: $PY_RUNTIME_ENV" >&2
  echo "[run_xr_client][ERROR] Rebuild the XR Gate package." >&2
  exit 1
fi
# shellcheck source=/dev/null
source "$PY_RUNTIME_ENV"
export XR_ROOT_PROJECT="${XR_ROOT_PROJECT:-$PACKAGE_ROOT}"
export ROOT_PROJECT="${ROOT_PROJECT:-$XR_ROOT_PROJECT}"
export XR_COMMON_SCRIPTS_ROOT="${XR_COMMON_SCRIPTS_ROOT:-$PACKAGE_ROOT/devices/common/linux/scripts}"
export XR_CLIENT_CONFIG_DIR="${XR_CLIENT_CONFIG_DIR:-$XR_PYTHON_ROOT/xr_client/configs}"
if [[ ! -x "$PYTHON" ]]; then
  echo "[run_xr_client][ERROR] package Python not found: $PYTHON" >&2
  exit 1
fi
if [[ $# -eq 0 ]]; then
  echo "Usage: ./run_xr_client.sh --config <profile> [xr_client options]" >&2
  echo "       ./run_xr_client.sh --config-server [--host HOST] [--port PORT]" >&2
  echo "Examples:" >&2
  echo "  ./run_xr_client.sh --config xreal_ultra" >&2
  echo "  ./run_xr_client.sh --config xreal_ultra --no-imu" >&2
  echo "  ./run_xr_client.sh --config pico4_ultra" >&2
  echo "  ./run_xr_client.sh --config pico4_ultra_kb4" >&2
  echo "  ./run_xr_client.sh --config leap_motion_uvc_nrf54l15" >&2
  echo "  ./run_xr_client.sh --config leap_motion_uvc" >&2
  echo "Available profiles:" >&2
  find "$XR_CLIENT_CONFIG_DIR" -maxdepth 1 -type f -name '*.json' -printf '  %f\n' 2>/dev/null | sort >&2 || true
  exit 2
fi
if [[ "$1" == "--config-server" ]]; then
  shift
  exec "$PYTHON" "$XR_PYTHON_ROOT/xr_client/config_server.py" "$PACKAGE_ROOT/run_xr_client.sh" "$@"
fi
exec "$PYTHON" "$XR_PYTHON_ROOT/xr_client/xr_backend_client.py" "$@"
EOF_RUNNER
chmod +x "$XR_OUT_ROOT/run_xr_client.sh"

cat > "$XR_OUT_ROOT/README_RUN.md" <<'EOF2'
# XR Gate Linux runtime package

This package contains hardware-neutral runtime components and multiple device/
tracking profiles. Select the active stack explicitly through the xr_client
config; the package itself is not tied to XREAL Ultra.

Examples:

```bash
./run_xr_client.sh --config xreal_ultra
./run_xr_client.sh --config xreal_ultra --no-imu
./run_xr_client.sh --config xreal_ultra_tcp
./run_xr_client.sh --config pico4_ultra
./run_xr_client.sh --config pico4_ultra_kb4
./run_xr_client.sh --config leap_motion_uvc_nrf54l15
./run_xr_client.sh --config leap_motion_uvc
./run_xr_client.sh --config-server
```

Config names are resolved from `bin/python/xr_client/configs`; an explicit JSON
path is also accepted. Device and tracking environments referenced by a config
are loaded from `devices/<profile>/`.

Included runtime profiles are controlled at package-build time with
`XR_PACKAGE_PROFILES`; advanced builds may override `XR_PACKAGE_DEVICE_TARGETS`
and `XR_PACKAGE_CONFIG_PROFILES` separately. Pure vendor binaries/helpers are
built by default and can be disabled with:

```bash
XR_BUILD_VENDOR_COMPONENTS=0 \
  ./devices/common/linux/scripts/build/install_xr_gate_out.sh
```

The generic dependency installer is:

```bash
./devices/common/linux/scripts/runtime/install_runtime_deps_ubuntu.sh
```

On X11 (AMD or NVIDIA), configure the headset before starting SteamVR to avoid
display mode and placement problems:

```bash
./configure_openvr_display.sh 3840x1080     # defaults to 60 Hz
./configure_openvr_display.sh 3840x1080 90  # optional explicit rate
```

Choose the reference monitor, then the headset by EDID name, output or number.
The reference monitor becomes primary and the headset is placed to its right.
Use the registration command printed by the script to align the SteamVR window.
Requires python3 and xrandr; no xdotool. On Wayland use desktop display settings.

To try a custom refresh rate on X11, first enable the headset's existing SBS
mode, then add and apply the experimental mode (replace DP-6 with your output):

```bash
python3 ./add_openvr_mode.py DP-6 70 && \
  ./configure_openvr_display.sh 3840x1080 70
```

Recreate the mode after restarting X11. Driver and headset acceptance is not
guaranteed; see the [SteamVR Linux guide](https://github.com/vladoshub/xr-gate/blob/main/readme/steamvr-linux.md#custom-refresh-rates-x11)
for NVIDIA and AMD notes.

To move a windowed SteamVR display to the headset (X11/XWayland):

```bash
sudo apt install xdotool x11-xserver-utils
./move_openvr_window.sh
```

Select the headset display and keep the helper running. Run with `--choose` to
select a different display.

`openvr_helper.sh` configures and registers the driver by default, without starting
or stopping Steam. Close SteamVR before registration; Steam may remain open.
Use `--steam` or `--steamvr` to start either explicitly. On Wayland, optional
windowed SBS launches use XWayland and require Steam to be closed first.
Registration cannot save that environment for future manual launches: fully exit
Steam and start it manually with
`env -u WAYLAND_DISPLAY XDG_SESSION_TYPE=x11 SDL_VIDEODRIVER=x11 steam`.
GNOME Wayland/NVIDIA remains experimental; compare with X11 if frames stall.
`XR_DISPLAY_FREQUENCY_HZ` accepts fractional rates and reuses an installed package
for the same device; its `60HZ`/`90HZ` name does not restrict the requested rate.
Configure the physical headset display to the same supported rate.

For Direct Mode on X11:

```bash
XR_OPENVR_DISPLAY_MODE=direct XR_DISPLAY_FREQUENCY_HZ=60 ./openvr_helper.sh --steamvr
```

Choose the headset display once; `--choose-output` selects again. The launcher
remembers its EDID, sets `non-desktop=1`, and disables its desktop output before
SteamVR attempts exclusive acquisition. Use `XR_OPENVR_OUTPUT=DP-2` for explicit
selection. Direct Mode needs no window-moving helper or xdotool.
Without `--steamvr`/`--steam`, the helper only registers Direct Mode settings without changing displays;
`XR_OPENVR_SET_DISPLAY=0` skips it. Physical output selection is X11-only.
In extended SBS, Alyx's desktop mirror can be disabled with `-nowindow` in its
game launch options.

Mercury hand-tracking models remain a separately distributed optional artifact.
Install them into `bin/hand-tracking-models/mercury`.

To select a Bluetooth adapter by hardware model and MAC without unplugging it,
stop XR Gate/controller capture and run:

```bash
python3 bin/scripts/override_controller/select_bluetooth_adapter.py
```

The selector enables the chosen adapter before disabling the others (disconnecting
their devices). Enter cancels. Use `--list` for inventory without changes, or
`--adapter <MAC>` for a known selection. Rerun after reboot/hotplug if needed;
pairings are not transferred between adapters. If access is denied, rerun with
`sudo`. Requires Python 3, BlueZ and `busctl`; udev supplies extra model details.
EOF2

if package_include_xrizer_helpers; then
  cat >> "$XR_OUT_ROOT/README_RUN.md" <<'EOF2'

Optional xrizer launchers are included because the xrizer package is present:

```bash
./run_xrizer_register.sh
./run_xrizer_openvr_app_via_monado.sh --print-steam-options
./run_xrizer_collect_logs.sh
```

xrizer remains licensed under GPL-3.0-or-later. Its license and the exact
Corresponding Source used for this binary are included at:

```text
LICENSES/GPL-3.0-or-later.txt
SOURCES/xrizer/SOURCE.txt
SOURCES/xrizer/xrizer-corresponding-source-<commit>.tar.gz
```
EOF2
fi


# The deploy root should stay runtime-only and flat. Service-specific launch
# material belongs under devices/<target> or bin/scripts; Python runtime code
# belongs under bin/python. Remove stale directories from older package layouts.
for stale_dir in \
  "$XR_OUT_ROOT/backends" \
  "$XR_OUT_ROOT/bridges" \
  "$XR_OUT_ROOT/capture_service" \
  "$XR_OUT_ROOT/drivers" \
  "$XR_OUT_ROOT/override_controller" \
  "$XR_OUT_ROOT/runtime_adapters" \
  "$XR_OUT_ROOT/tools" \
  "$XR_OUT_ROOT/xr_client" \
  "$XR_OUT_ROOT/apps"; do
  rm -rf "$stale_dir"
done

# Keep the user-editable emulation profile at the launcher's canonical path.
# Copy it after removing stale source trees, otherwise runtime_adapters cleanup
# deletes the profile and the runtime silently uses built-in wrist controls.
copy_file "$XR_ROOT_PROJECT/runtime_adapters/xr_runtime_adapter/configs/emulation-controller.json" \
  "$XR_OUT_ROOT/runtime_adapters/xr_runtime_adapter/configs/emulation-controller.json"

# Quick package sanity checks.
required=(
  "$XR_OUT_ROOT/run_xr_client.sh"
  "$XR_OUT_ROOT/openvr_helper.sh"
  "$XR_OUT_ROOT/run_openvr.sh"
  "$XR_OUT_ROOT/add_openvr_mode.py"
  "$XR_OUT_ROOT/configure_openvr_display.sh"
  "$XR_OUT_BIN_ROOT/scripts/drivers/steam_vr/configure_openvr_display.py"
  "$XR_OUT_BIN_ROOT/scripts/drivers/steam_vr/start_openvr.py"
  "$XR_OUT_ROOT/move_openvr_window.sh"
  "$XR_OUT_BIN_ROOT/scripts/drivers/steam_vr/move_openvr_window.sh"
  "$XR_OUT_ROOT/runtime_adapters/xr_runtime_adapter/configs/emulation-controller.json"
  "$XR_OUT_ROOT/devices/common/common.env"
  "$XR_OUT_ROOT/devices/common/linux/scripts/capture_service/start_capture_service.sh"
  "$XR_OUT_BIN_ROOT/python/xr_client/xr_backend_client.py"
  "$XR_OUT_BIN_ROOT/python/xr_client/config_server.py"
  "$XR_OUT_BIN_ROOT/capture_service_cpp/configs/xreal_ultra_tcp_input.yaml"
  "$XR_OUT_BIN_ROOT/python/xr_client/startup_rules.py"
  "$XR_OUT_BIN_ROOT/python/xr_client/configs/service_startup_rules.yaml"
  "$XR_OUT_BIN_ROOT/capture_service_cpp/capture_service_cpp"
  "$XR_OUT_BIN_ROOT/capture_service_cpp/capture_tcp_probe"
  "$XR_OUT_BIN_ROOT/scripts/capture_service_cpp/start_capture_service_cpp.sh"
  "$XR_OUT_BIN_ROOT/scripts/override_controller/select_bluetooth_adapter.py"
  "$XR_OUT_BIN_ROOT/python/capture_client/client.py"
  "$XR_OUT_BIN_ROOT/python-runtime/env.sh"
  "$XR_OUT_BIN_ROOT/python-runtime/venv/bin/python"
  "$XR_OUT_ROOT/LICENSE"
  "$XR_OUT_ROOT/LICENSES/MIT.txt"
  "$XR_OUT_ROOT/THIRD_PARTY_NOTICES.md"
  "$XR_OUT_BIN_ROOT"
)
for target in ${XR_PACKAGE_DEVICE_TARGETS:-$XR_TARGET_DEVICE}; do
  required+=("$XR_OUT_ROOT/devices/$target")
  if [[ "$target" == "xreal_ultra" ]]; then
    required+=(
      "$XR_OUT_BIN_ROOT/python/xr_client/configs/xreal_ultra_tcp.json"
      "$XR_OUT_ROOT/devices/xreal_ultra/xreal_ultra_tcp_tracking.env"
    )
  fi
  if [[ "$target" == "pico4_ultra" ]]; then
    required+=(
      "$XR_OUT_BIN_ROOT/python/xr_client/configs/pico4_ultra_kb4.json"
      "$XR_OUT_ROOT/devices/pico4_ultra/pico4_ultra.env"
      "$XR_OUT_ROOT/devices/pico4_ultra/pico4_ultra_kb4_tracking.env"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/capture_service/pico_tcp_input.yaml"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/capture_service/pico_tcp_input_kb4.yaml"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/basalt_vio/pico-basalt-calib.json"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/basalt_vio/pico-basalt-kb4-left-first-calib.json"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/basalt_vio/basalt-vio-config.json"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/basalt_vio/profiles/pico4ultra_front_rectified.env"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/basalt_vio/profiles/pico4ultra_front_kb4.env"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/mercury_hand_tracking/profiles/pico4ultra_front_kb4.env"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/xr_video/profiles/pico4ultra_front_kb4.env"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/xr_spatial/profiles/pico4ultra_front_kb4.env"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/xr_runtime_adapter/pico4_ultra.json"
      "$XR_OUT_ROOT/devices/pico4_ultra/configs/xr_runtime_adapter/pico4_ultra_kb4.json"
    )
  fi
  if [[ -f "$XR_OUT_ROOT/devices/$target/configs/xr_runtime_adapter/xr_21_joint_hand_viewer_verified.json" ]]; then
    required+=("$XR_OUT_ROOT/devices/$target/configs/xr_runtime_adapter/emulation-controller.json")
  fi
done
for profile in ${XR_PACKAGE_CONFIG_PROFILES:-${XR_PACKAGE_PROFILES:-}}; do
  required+=("$XR_OUT_BIN_ROOT/python/xr_client/configs/$profile.json")
done
if [[ -d "$XR_OUT_BIN_ROOT/drivers/xrizer" ]]; then
  required+=(
    "$XR_OUT_ROOT/LICENSES/GPL-3.0-or-later.txt"
    "$XR_OUT_ROOT/SOURCES/xrizer/SOURCE.txt"
    "$XR_OUT_ROOT/SOURCES/xrizer/SHA256SUMS.txt"
  )
  packaged_xrizer_source="$(find "$XR_OUT_ROOT/SOURCES/xrizer" -maxdepth 1 -type f \
    -name 'xrizer-corresponding-source-*.tar.gz' -print -quit)"
  [[ -n "$packaged_xrizer_source" && -f "$packaged_xrizer_source" ]] || \
    fatal "packaged xrizer Corresponding Source archive is missing"
fi
for p in "${required[@]}"; do
  if [[ ! -e "$p" ]]; then
    if [[ "$XR_PACKAGE_ALLOW_PARTIAL" == "1" ]]; then
      log "partial package: required path missing for full runtime: $p"
    else
      fatal "packaged required path missing: $p"
    fi
  fi
done

log "Package ready: $XR_OUT_ROOT"
find "$XR_OUT_ROOT" -maxdepth 4 -type f \( -name '*.sh' -o -perm -111 \) | sed "s#^#[package_device_out:${XR_TARGET_DEVICE}] file #"
