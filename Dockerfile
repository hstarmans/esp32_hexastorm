FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive
ARG IDF_VERSION=v5.5.2
ARG MICROPYTHON_VERSION=v1.28.0

ENV IDF_PATH=/opt/esp/idf \
    IDF_TOOLS_PATH=/opt/esp \
    IDF_SKIP_TOOLS_CHECK=1 \
    IDF_SKIP_CHECK_SUBMODULES=1 \
    MICROPYTHON_DIR=/opt/micropython \
    FPGA_VENV=/opt/fpga-venv

# Use HTTPS mirrors (some networks block plain HTTP). The base image lacks CA certificates, so
# ca-certificates is bootstrapped without TLS peer checks; apt still verifies GPG signatures.
RUN sed -i 's|http://|https://|g' /etc/apt/sources.list.d/ubuntu.sources \
    && apt-get -o Acquire::https::Verify-Peer=false update \
    && apt-get -o Acquire::https::Verify-Peer=false install -y --no-install-recommends ca-certificates

# Minimal system build dependencies for ESP-IDF, mpy-cross, and MicroPython unix/esp32 ports.
RUN apt-get update && apt-get install -y --no-install-recommends \
        bison \
        build-essential \
        ca-certificates \
        ccache \
        cmake \
        curl \
        flex \
        git \
        gperf \
        libffi-dev \
        libssl-dev \
        libusb-1.0-0 \
        ninja-build \
        pkg-config \
        python3 \
        python3-pip \
        python3-venv \
        wget \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'

# Shallow-clone ESP-IDF and only the submodules an ESP32-S3 build compiles. Skipped: BT controller
# libs for other chips, OpenThread, and BLE mesh (all guarded by target/Kconfig checks in IDF).
# IDF_SKIP_CHECK_SUBMODULES=1 stops CMake from re-fetching them at build time.
# Falls back to a blobless clone if a submodule SHA is unadvertised.
RUN git clone --depth 1 --branch "${IDF_VERSION}" https://github.com/espressif/esp-idf.git "${IDF_PATH}" \
    && for sm in \
        components/bt/controller/lib_esp32 \
        components/bt/controller/lib_esp32c2/esp32c2-bt-lib \
        components/bt/controller/lib_esp32c5/esp32c5-bt-lib \
        components/bt/controller/lib_esp32c6/esp32c6-bt-lib \
        components/bt/controller/lib_esp32h2/esp32h2-bt-lib \
        components/bt/esp_ble_mesh/lib/lib \
        components/openthread/openthread \
        components/openthread/lib; \
       do git -C "${IDF_PATH}" config "submodule.${sm}.update" none; done \
    && (git -C "${IDF_PATH}" submodule update --init --recursive --depth 1 --jobs 8 \
        || git -C "${IDF_PATH}" submodule update --init --recursive --filter=blob:none --jobs 8)

# Install only ESP32-S3-required IDF tools (skipping riscv32, gdb, openocd, QEMU, other chips)
# plus the IDF Python environment and asset tools (freezefs/pyclean).
RUN python3 "${IDF_PATH}/tools/idf_tools.py" --idf-path "${IDF_PATH}" install \
        --targets=esp32s3 xtensa-esp-elf esp32ulp-elf esp-rom-elfs \
    && python3 "${IDF_PATH}/tools/idf_tools.py" --idf-path "${IDF_PATH}" install-python-env \
    && bash -lc '. "${IDF_PATH}/export.sh" && pip install --no-cache-dir "freezefs>=2.4" "pyclean>=3.1.0"' \
    && rm -rf "${IDF_TOOLS_PATH}/dist"

# Shallow-clone MicroPython with only the submodules needed by ESP32-S3 and unix tests,
# build mpy-cross, and initialize ESP32 port submodules.
RUN git clone --depth 1 --branch "${MICROPYTHON_VERSION}" \
        https://github.com/micropython/micropython.git "${MICROPYTHON_DIR}" \
    && (git -C "${MICROPYTHON_DIR}" submodule update --init --depth 1 lib/berkeley-db-1.xx lib/micropython-lib \
        || git -C "${MICROPYTHON_DIR}" submodule update --init --filter=blob:none lib/berkeley-db-1.xx lib/micropython-lib) \
    && make -C "${MICROPYTHON_DIR}/mpy-cross" -j"$(nproc)" \
    && bash -lc '. "${IDF_PATH}/export.sh" && make -C "${MICROPYTHON_DIR}/ports/esp32" BOARD=ESP32_GENERIC_S3 submodules && rm -rf "${MICROPYTHON_DIR}/ports/esp32/build-ESP32_GENERIC_S3"'

ENV MICROPY_MPYCROSS=${MICROPYTHON_DIR}/mpy-cross/build/mpy-cross

# Isolated Python venv for Amaranth/YoWASP iCE40UP5K FPGA bitstream synthesis
# (kept separate from ESP-IDF's Python env to avoid dependency conflicts).
RUN python3 -m venv "${FPGA_VENV}" \
    && "${FPGA_VENV}/bin/pip" install --no-cache-dir \
        "amaranth>=0.5.10,<0.6" \
        "yowasp-yosys>=0.71.0.0.post1285" \
        "yowasp-nextpnr-ice40>=0.11.1.0.post826" \
        "numpy>=2.0"

COPY docker/build-firmware.sh /usr/local/bin/build-firmware.sh
COPY docker/build_fpga.py /usr/local/bin/build_fpga.py
RUN chmod +x /usr/local/bin/build-firmware.sh /usr/local/bin/build_fpga.py

WORKDIR /workspace
CMD ["/usr/local/bin/build-firmware.sh"]
