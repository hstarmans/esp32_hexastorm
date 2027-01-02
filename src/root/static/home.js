// @ts-check

/**
 * TYPE DEFINITIONS
 * These help VS Code understand your data structures.
 */

/**
 * @typedef {Object} PrintJob
 * @property {string} filename - The name of the file being printed
 * @property {number} currentline - Current line number
 * @property {number} totallines - Total lines in file
 * @property {number} printingtime - Elapsed time in seconds
 * @property {number} line_spacing_um - Line spacing in micrometers
 * @property {number} laserpower - Laser power level
 * @property {boolean} singlefacet - Whether single facet mode is on
 * @property {number[]} workspace_origin - The [x, y, z] starting offset vector
 */

/**
 * @typedef {Object} Components
 * @property {boolean} rotating - Is the motor turning?
 * @property {boolean} laser - Is the laser on?
 * @property {boolean|null} diodetest - null=not run, true=pass, false=fail
 * @property {number} spindle - Spindle PWM speed (0-255)
 * @property {number} fan - Fan PWM speed (0-255)
 */

/**
 * @typedef {Object} LaneCalibration
 * @property {number} scan_scale
 * @property {number} step_scale
 * @property {number} seam_offset_mm
 * @property {number} bidir_v_offset_mm
 * @property {number} tilt_deg
 */

/**
 * @typedef {Object} Calibration
 * @property {number[]} [camera_position] - Camera target position [x, y, z]
 * @property {boolean[]} [camera_position_axes] - Active axes mask [x, y, z] for camera moves
 * @property {number} [camera_exposure_ms] - Camera exposure time in ms
 * @property {number} [alignment_laser_power] - Optional alignment laser power
 * @property {Record<string, {scan: number, orth: number}>} [facets] - Per-facet offsets in mm
 * @property {LaneCalibration} [lanes] - Lane and scale calibration values
 * @property {any} [last_report] - Last verified camera calibration report
 */

/**
 * @typedef {Object} MachineState
 * @property {boolean} printing - Is the machine currently printing?
 * @property {boolean} paused - Is the print paused?
 * @property {boolean} [estop] - Is the machine in emergency stop state?
 * @property {PrintJob} job - The current job details
 * @property {Components} components - Hardware status
 * @property {Calibration} [calibration] - Camera calibration & offsets
 * @property {number[]} mpos - Machine position mm [x, y, z]
 * @property {number[]} wpos - Spindle workspace position mm [x, y, z]
 * @property {number[]} [laser_wpos] - Laser workspace position mm [x, y, z]
 * @property {'laser'|'spindle'} [active_tool] - Active coordinate tool
 * @property {boolean} [tools_linked] - Whether Laser & Spindle zeroes move together cleanly
 * @property {{active?: string, linked?: boolean, laser?: {offset_x: number, offset_y: number, offset_z: number}}} [tools] - Tool offsets config
 * @property {number} [notauthorized] - Optional flag if session is invalid
 * @property {string} [status] - Optional operational status message
 * @property {string|null} [error_message] - Optional error message from print job
 * @property {string[]} [files] - Available job filenames in the upload folder
 */

// --- MAIN LOGIC ---

document.addEventListener("alpine:init", () => {

    // 1. CENTRAL API HELPER
    window.api = {
        /**
         * Basic post request with error handling and state update
         * @param {string} url 
         * @param {Object} [payload={}] 
         */
        async post(url, payload = {}) {
            try {
                const res = await fetch(url, {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(payload),
                });

                let data = null;
                try {
                    data = await res.json();
                } catch (_) { }

                if (!res.ok) {
                    const errorMsg = data?.error || data?.error_message || res.statusText || "Request failed";
                    console.warn(`API ${url} returned ${res.status}:`, errorMsg);
                    Alpine.store('machine').update({
                        error_message: errorMsg
                    });
                    return;
                }

                if (data) {
                    Alpine.store('machine').update(data);
                }

            } catch (err) {
                console.error(url, err);
                Alpine.store('machine').update({
                    error_message: "Network Error: Could not connect to machine."
                });
            }
        },

        /**
         * Universal function for all motion types
         * @param {number[]} position 
         * @param {boolean} [absolute=true] 
         * @param {boolean} [workspace=false] 
         * @param {string|null} [tool=null]
         */
        gotopoint(position, absolute = true, workspace = false, tool = null) {
            /** @type {Record<string, any>} */
            const payload = { position, absolute, workspace };
            if (tool) {
                payload.tool = tool;
            }
            this.post('/gotopoint', payload);
        },

        /**
         * Switch active workspace coordinate tool ('laser' | 'spindle')
         * @param {string} tool
         */
        setActiveTool(tool) {
            this.post('/api/tools/active', { tool });
        },

        /**
         * Set whether Laser and Spindle work zeroes stay linked when zeroing
         * @param {boolean} linked
         */
        setToolsLinked(linked) {
            this.post('/api/tools/linked', { linked: Boolean(linked) });
        },

        /**
         * Clears active error state
         */
        clearError() {
            this.post('/clearerror');
        },

        /**
         * Save camera calibration position and/or active axes mask [x, y, z]
         * @param {number[] | null} [position]
         * @param {boolean[] | null} [axes]
         */
        saveCameraPos(position = null, axes = null) {
            /** @type {{ position?: number[], axes?: boolean[] }} */
            const payload = {};
            if (position !== null && position !== undefined) {
                payload.position = position;
            }
            if (axes !== null && axes !== undefined) {
                payload.axes = axes;
            }
            this.post('/api/calibration/save_camera_pos', payload);
        },

        /**
         * Move laser head directly to camera calibration position
         */
        moveToCamera() {
            this.post('/api/calibration/move_to_camera');
        },

        /**
         * Set camera exposure in milliseconds
         * @param {number} exposure_ms
         */
        setCameraExposure(exposure_ms) {
            this.post('/api/camera/settings', { exposure_ms: Number(exposure_ms) });
        },

        /**
         * Run optical scan visibility calibration
         * @param {number} [facet=0]
         * @param {number} [step=20]
         * @param {boolean} [background=false]
         * @returns {Promise<any>}
         */
        async runScanVisibility(facet = 0, step = 20, background = false) {
            try {
                const res = await fetch('/api/calibration/scan_visibility', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ facet, step, fast: true, background })
                });
                if (!res.ok) {
                    const err = await res.text();
                    throw new Error(err || `HTTP ${res.status}`);
                }
                return await res.json();
            } catch (e) {
                console.error("Scan visibility error:", e);
                throw e;
            }
        },

        /**
         * Run camera Z-axis focus sweep (optional coarse hill-climb + beam waist parabola fit)
         * @param {number} [facet=0]
         * @param {number} [zRangeMm=0.8]
         * @param {number} [zStepMm=0.2]
         * @param {boolean} [background=false]
         * @param {number} [coarseRangeMm=0.0]
         * @returns {Promise<any>}
         */
        async runFocusSweep(facet = 0, zRangeMm = 0.8, zStepMm = 0.2, background = false, coarseRangeMm = 0.0) {
            try {
                const res = await fetch('/api/calibration/focus_sweep', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        facet,
                        z_range_mm: zRangeMm,
                        z_step_mm: zStepMm,
                        coarse_range_mm: coarseRangeMm,
                        background
                    })
                });
                if (!res.ok) {
                    const err = await res.text();
                    throw new Error(err || `HTTP ${res.status}`);
                }
                return await res.json();
            } catch (e) {
                console.error("Focus sweep error:", e);
                throw e;
            }
        },

        /**
         * Toggle or configure dot preview ("Preview Dots")
         * @param {boolean} [enabled]
         * @param {string|number} [facet]
         * @returns {Promise<any>}
         */
        async showBounds(enabled, facet) {
            try {
                /** @type {Record<string, any>} */
                const payload = {};
                if (enabled !== undefined) payload.enabled = enabled;
                if (facet !== undefined) payload.facet = facet;
                const res = await fetch('/api/calibration/show_bounds', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });
                if (!res.ok) {
                    const err = await res.text();
                    throw new Error(err || `HTTP ${res.status}`);
                }
                return await res.json();
            } catch (e) {
                console.error("Preview dots error:", e);
                throw e;
            }
        },

        /**
         * Run multi-facet dot calibration on-board
         * @param {number} [iterations=2]
         * @param {number} [num_dots=6]
         * @returns {Promise<any>}
         */
        async runCalibration(iterations = 2, num_dots = 6) {
            try {
                const res = await fetch('/api/calibration/calibrate', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ iterations, num_dots })
                });
                if (!res.ok) {
                    const err = await res.text();
                    throw new Error(err || `HTTP ${res.status}`);
                }
                return await res.json();
            } catch (e) {
                console.error("Facet calibration error:", e);
                throw e;
            }
        },

        /**
         * Run Verified Calibration (pattern_error) comparing Before vs After 2D errors
         * @param {number} [num_dots=6]
         * @param {boolean} [calibrate_first=true]
         * @param {boolean} [background=false]
         * @param {string} [slicer='analytical']
         * @param {boolean} [full=false]
         * @returns {Promise<any>}
         */
        async runPatternError(num_dots = 6, calibrate_first = true, background = false, slicer = 'analytical', full = false) {
            try {
                const res = await fetch('/api/calibration/pattern_error', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ num_dots, calibrate_first, background, slicer, full })
                });
                if (!res.ok) {
                    const err = await res.text();
                    throw new Error(err || `HTTP ${res.status}`);
                }
                return await res.json();
            } catch (e) {
                console.error("Pattern error verification failed:", e);
                throw e;
            }
        },

        /**
         * Cancel any active background calibration workflow
         * @returns {Promise<any>}
         */
        async cancelCalibration() {
            try {
                const res = await fetch('/api/calibration/cancel', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({})
                });
                if (!res.ok) {
                    const err = await res.text();
                    throw new Error(err || `HTTP ${res.status}`);
                }
                return await res.json();
            } catch (e) {
                console.error("Cancel calibration failed:", e);
                throw e;
            }
        }
    };
    const api = window.api;

    // 2. GLOBAL MACHINE STORE
    Alpine.store('machine', {
        connected: false,
        printing: false,
        paused: false,
        estop: false,
        showCamera: false,

        toggleCamera() {
            this.showCamera = !this.showCamera;
            if (this.showCamera) {
                setTimeout(() => {
                    const el = document.getElementById('cameraPanel');
                    if (el) {
                        el.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
                    }
                }, 80);
            }
        },

        calibration: {
            camera_position: [90.0, 0.0, 10.0],
            camera_position_axes: [true, false, true],
            camera_exposure_ms: 200,
            alignment_laser_power: 30,
            visible_pixels: null,
            camera_frame: {
                rotation_deg: 0.0,
                orth_sign: 1,
                measured_scale_um_px: null,
                orthogonality_deg: null,
                calibrated: false
            },
            bounds_active: false,
            facets: {},
            last_report: null,
            task: {
                running: false,
                task: null,
                state: 'idle',
                phase: '',
                progress_pct: 0,
                step_current: 0,
                step_total: 0,
                message: '',
                last_capture_ms: 0,
                avg_capture_ms: 0,
                elapsed_ms: 0,
                error: null
            }
        },
        /** @type {PrintJob} */
        job: {
            filename: '',
            currentline: 0,
            totallines: 0,
            printingtime: 0,
            line_spacing_um: 10.0,
            laserpower: 0,
            singlefacet: false,
            workspace_origin: [0, 0, 0],
        },
        /** @type {Components} */
        components: {
            rotating: false,
            laser: false,
            diodetest: null,
            spindle: 0,
            fan: 0
        },
        error_message: null,
        mpos: [0.00, 0.00, 0.00], // machine position in mm
        wpos: [0.00, 0.00, 0.00], // spindle workspace position in mm
        laser_wpos: [0.00, 0.00, 0.00], // laser workspace position in mm
        /** @type {'laser'|'spindle'} */
        active_tool: 'laser',
        tools_linked: true,
        tools: {
            active: 'laser',
            linked: true,
            laser: { offset_x: 0.0, offset_y: 0.0, offset_z: 0.0 }
        },

        estimatedRemainingTime: 'Calculating...',
        /** @type {string[]} */
        files: Array.isArray(window.__INITIAL_FILES__) ? [...window.__INITIAL_FILES__] : [],

        /** @param {string[]} files */
        setFiles(files) {
            if (!Array.isArray(files)) return;
            const next = [...files];
            if (
                next.length === this.files.length &&
                next.every((f, idx) => f === this.files[idx])
            ) {
                return;
            }
            this.files = next;
        },

        /**
         * Updates the store with data from the server
         * @param {MachineState} data - The JSON object from the backend
         */
        update(data) {
            if (data.notauthorized !== undefined) {
                window.location.reload();
                return;
            }

            const isValidPacket = (
                typeof data.printing !== 'undefined' &&
                data.job &&
                data.components &&
                data.mpos &&
                data.wpos
            );

            if (!isValidPacket) {
                if (!data.status) {
                    console.warn("Ignored incomplete state packet:", data);
                }
                return;
            }

            this.connected = true;
            this.printing = data.printing;
            this.paused = data.paused || false;
            this.estop = data.estop || false;
            this.job = data.job;
            this.mpos = data.mpos;
            this.wpos = data.wpos;
            this.laser_wpos = data.laser_wpos || data.wpos;
            if (data.active_tool === 'spindle' || data.active_tool === 'laser') {
                this.active_tool = data.active_tool;
            }
            if (typeof data.tools_linked === 'boolean') {
                this.tools_linked = data.tools_linked;
            } else if (data.tools && typeof data.tools.linked === 'boolean') {
                this.tools_linked = data.tools.linked;
            }
            if (data.tools) {
                this.tools = data.tools;
            }
            if (Array.isArray(data.files)) {
                this.setFiles(data.files);
            }

            if (this.job && this.job.currentline >= 50 && this.job.totallines && this.job.printingtime > 0) {
                const timePerLine = this.job.printingtime / this.job.currentline;
                const remainingSec = Math.max(0, Math.round((this.job.totallines - this.job.currentline) * timePerLine));
                const hours = Math.floor(remainingSec / 3600);
                const mins = Math.floor((remainingSec % 3600) / 60);
                const secs = remainingSec % 60;
                const pad = (/** @type {number} */ n) => String(n).padStart(2, '0');
                this.estimatedRemainingTime = hours > 0 ? `${hours}:${pad(mins)}:${pad(secs)}` : `${pad(mins)}:${pad(secs)}`;
            } else {
                this.estimatedRemainingTime = 'Calculating...';
            }

            if (typeof data.error_message !== 'undefined') {
                const prevError = this.error_message;
                this.error_message = data.error_message;
                if (data.error_message && data.error_message !== prevError) {
                    setTimeout(() => {
                        const modalEl = document.getElementById('jobErrorModal');
                        if (modalEl) {
                            // @ts-ignore
                            const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
                            modal.show();
                        }
                    }, 50);
                }
            }

            if (data.components) {
                this.components.rotating = data.components.rotating;
                this.components.laser = data.components.laser;
                this.components.spindle = data.components.spindle;
                this.components.fan = data.components.fan;
                this.components.diodetest = data.components.diodetest ? JSON.parse(JSON.stringify(data.components.diodetest)) : null;
            }

            if (data.calibration) {
                this.calibration = data.calibration;
            }
        },

        /**
         * Calculates percentage for the progress bar
         * @returns {number} 0-100
         */
        get progressPercent() {
            if (!this.job || this.job.totallines === 0) return 0;
            return Math.round((this.job.currentline / this.job.totallines) * 100);
        },

        /**
         * Workspace coordinates for whichever tool ('laser' or 'spindle') is active
         * @returns {number[]}
         */
        get activeWpos() {
            return this.active_tool === 'laser' ? this.laser_wpos : this.wpos;
        }
    });

    // 3. MOVEMENT LOGIC (JOGGING / DIAL-IN)
    Alpine.data("movement", () => ({
        step: 10,

        init() {
            // @ts-ignore
            this.$el.addEventListener("step-change", (e) => {
                // @ts-ignore
                this.step = e.detail.step;
            });
        },

        /**
         * Handles clicking the arrow and homing buttons
         * @param {Event} e 
         */
        async handleClick(e) {
            // @ts-ignore
            const button = e.target.closest("[data-vector], [data-command]");
            if (!button || button.disabled) return;

            if (button.dataset.command === "home") {
                // Cast axes as a number array as well to keep things clean
                const axes = /** @type {number[]} */ (JSON.parse(button.dataset.axes));
                api.post("/home", { axes: axes });
            }
            else if (button.dataset.vector) {
                // Tell TypeScript this is definitely an array of numbers
                const vector = /** @type {number[]} */ (JSON.parse(button.dataset.vector));

                const targetPos = vector.map(v => v * this.step);

                // Call central API with absolute=false for jogging
                api.gotopoint(targetPos, false, false);
            }
        }
    }));

    // 4. COMMANDS LOGIC (HARDWARE ACTIONS)
    Alpine.data("commands", () => ({

        toggleLaser() { api.post('/control/laser'); },
        togglePrism() { api.post('/control/prism'); },
        diodeTest() { api.post('/control/diodetest'); },
        saveFacetMeans() { api.post('/control/save_facet_means'); },
        abort() { api.post('/control/abort'); },
        resetEstop() { api.post('/control/reset'); },

        /** @param {number} value */
        setSpindle(value) { api.post('/control/spindle', { value: value }); },

        /** @param {number} value */
        setFan(value) { api.post('/control/fan', { value: value }); },

        /** @param {'laser'|'spindle'} tool */
        setActiveTool(tool) { api.setActiveTool(tool); },

        toggleToolsLinked() {
            api.setToolsLinked(!Alpine.store('machine').tools_linked);
        },

        /** @param {number[]} [axes=[1, 1, 1]] */
        setWorkspaceZero(axes = [1, 1, 1]) {
            api.post('/setworkspacezero', {
                axes: axes,
                tool: Alpine.store('machine').active_tool,
                linked: Alpine.store('machine').tools_linked
            });
        },

        goToWorkZero() {
            api.gotopoint([0, 0, 0], true, true, Alpine.store('machine').active_tool);
        },

        /** @param {number[]} [axes=[1, 1, 1]] */
        homeAxes(axes = [1, 1, 1]) { api.post('/home', { axes: axes }); },

        /** * @param {number[]} position 
         * @param {boolean} [workspace=true] 
         */
        goto(position, workspace = true) {
            const tool = workspace ? Alpine.store('machine').active_tool : null;
            api.gotopoint(position, true, workspace, tool);
        },

        stopPrint() { api.post('/print/control', { action: 'stop' }); },
        pausePrint() { api.post('/print/control', { action: 'pause' }); },

        // Reboot state & handlers
        rebooting: false,
        countdown: 10,
        rebootError: null,
        rebootInterval: null,

        resetRebootState() {
            this.rebooting = false;
            this.countdown = 10;
            this.rebootError = null;
            if (this.rebootInterval) {
                clearInterval(this.rebootInterval);
                this.rebootInterval = null;
            }
        },

        async confirmReboot() {
            this.rebooting = true;
            this.rebootError = null;
            this.countdown = 10;

            try {
                const res = await fetch("/reset", {
                    method: "POST",
                    headers: { "Content-Type": "application/json" }
                });

                if (!res.ok) {
                    throw new Error(`Server returned error status ${res.status}`);
                }

                if (this.rebootInterval) {
                    clearInterval(this.rebootInterval);
                }

                this.rebootInterval = setInterval(async () => {
                    this.countdown--;

                    if (this.countdown <= 7 && this.countdown > 0) {
                        try {
                            const ping = await fetch('/', { method: 'HEAD', cache: 'no-store' });
                            if (ping.ok) {
                                clearInterval(this.rebootInterval);
                                window.location.reload();
                                return;
                            }
                        } catch (_) { }
                    }

                    if (this.countdown <= 0) {
                        clearInterval(this.rebootInterval);
                        window.location.reload();
                    }
                }, 1000);

            } catch (err) {
                this.rebooting = false;
                this.rebootError = "Reboot command failed: " + (err instanceof Error ? err.message : String(err));
            }
        },

        async reboot() {
            const modalEl = document.getElementById('rebootModal');
            if (modalEl) {
                this.resetRebootState();
                // @ts-ignore
                const modal = bootstrap.Modal.getOrCreateInstance(modalEl);
                modal.show();
            } else {
                this.confirmReboot();
            }
        },
    }));

    // 5. UPLOAD LOGIC
    Alpine.data("fileUploader", () => ({
        /** @type {File | null} */
        file: null,
        isUploading: false,
        progress: 0,
        errorMessage: '',
        /** @type {XMLHttpRequest | null} */
        xhr: null,

        get isDuplicate() {
            const files = Alpine.store('machine')?.files;
            return Boolean(this.file && Array.isArray(files) && files.includes(this.file.name));
        },

        /** @param {Event} e */
        handleFileSelect(e) {
            const target = /** @type {HTMLInputElement} */ (e.target);
            if (target.files && target.files.length > 0) {
                this.file = target.files[0];
            } else {
                this.file = null;
            }
            this.errorMessage = '';
            this.progress = 0;
        },

        reset() {
            this.file = null;
            this.progress = 0;
            this.isUploading = false;
            this.errorMessage = '';
            // @ts-ignore
            if (this.$refs.fileInput) {
                // @ts-ignore
                this.$refs.fileInput.value = '';
            }
        },

        upload() {
            if (!this.file) return;

            this.isUploading = true;
            this.progress = 0;
            this.errorMessage = '';

            this.xhr = new XMLHttpRequest();

            if (this.xhr.upload) {
                this.xhr.upload.addEventListener("progress", (e) => {
                    if (e.lengthComputable) {
                        this.progress = Math.round((e.loaded / e.total) * 100);
                    }
                });
            }

            this.xhr.addEventListener("load", () => {
                if (!this.xhr) return;

                if (this.xhr.status === 200) {
                    this.progress = 100;
                    try {
                        const payload = JSON.parse(this.xhr.responseText || '{}');
                        if (Array.isArray(payload?.files)) {
                            Alpine.store('machine').setFiles(payload.files);
                        }
                    } catch (_) { }
                    setTimeout(() => {
                        this.reset();
                        const modalEl = document.getElementById('uploadfilemodal');
                        if (modalEl) {
                            // @ts-ignore
                            bootstrap.Modal.getOrCreateInstance(modalEl).hide();
                        }
                    }, 500);
                } else {
                    this.handleError(`Server Error: ${this.xhr.status} - ${this.xhr.statusText}`);
                    this.isUploading = false;
                }
            });

            this.xhr.addEventListener("error", () => {
                this.handleError("Network Error during upload");
            });

            this.xhr.addEventListener("abort", () => {
                this.isUploading = false;
                this.progress = 0;
                this.errorMessage = "Upload cancelled";
            });

            this.xhr.open("POST", "/upload");
            this.xhr.setRequestHeader("Content-Disposition", `attachment; filename="${this.file.name}"`);
            this.xhr.setRequestHeader("Content-Type", "application/octet-stream");
            this.xhr.send(this.file);
        },

        cancel() {
            if (this.xhr) this.xhr.abort();
            this.isUploading = false;
        },

        /** @param {string} msg */
        handleError(msg) {
            this.errorMessage = msg;
            this.isUploading = false;
            this.progress = 0;
        }
    }));

    // 6. DELETE FILE LOGIC
    Alpine.data("fileDeleter", () => ({
        isDeleting: false,
        confirming: false,
        selectedFile: '',
        errorMessage: '',

        /** @param {string[]} files */
        syncSelectedFile(files) {
            const list = Array.isArray(files) ? files : [];
            if (list.length === 0) {
                this.selectedFile = '';
                this.confirming = false;
            } else if (!this.selectedFile || !list.includes(this.selectedFile)) {
                this.selectedFile = list[0];
                this.confirming = false;
            }
            this.$nextTick(() => {
                // @ts-ignore
                const select = this.$refs.fileSelector;
                if (select && select.value !== this.selectedFile) {
                    select.value = this.selectedFile;
                }
            });
        },

        init() {
            this.syncSelectedFile(Alpine.store('machine').files);

            this.$watch('$store.machine.files', (files) => {
                this.syncSelectedFile(files);
            });

            this.$watch('selectedFile', () => {
                this.errorMessage = '';
            });

            window.addEventListener('hexastorm:select-delete-file', (ev) => {
                const file = ev instanceof CustomEvent ? ev.detail?.file : '';
                if (!file) return;
                this.selectedFile = file;
                this.errorMessage = '';
                this.confirming = true;
                this.$nextTick(() => {
                    // @ts-ignore
                    const select = this.$refs.fileSelector;
                    if (select) select.value = file;
                });
                const modalEl = document.getElementById('deletefilemodal');
                if (modalEl) {
                    // @ts-ignore
                    bootstrap.Modal.getOrCreateInstance(modalEl).show();
                }
            });
        },

        requestConfirm() {
            /** @type {HTMLSelectElement} */
            // @ts-ignore
            const select = this.$refs.fileSelector;
            const target = this.selectedFile || (select ? select.value : '');
            if (!target) {
                this.errorMessage = 'Please select a file first.';
                return;
            }
            this.selectedFile = target;
            this.errorMessage = '';
            this.confirming = true;
        },

        cancelConfirm() {
            this.confirming = false;
            this.errorMessage = '';
        },

        async deleteFile() {
            if (!this.selectedFile) return;

            this.isDeleting = true;
            this.errorMessage = '';

            try {
                const res = await fetch('/deletefile', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ file: this.selectedFile })
                });

                if (res.ok) {
                    try {
                        const payload = await res.json();
                        if (Array.isArray(payload?.files)) {
                            Alpine.store('machine').setFiles(payload.files);
                        }
                    } catch (_) { }
                    this.confirming = false;
                    const modalEl = document.getElementById('deletefilemodal');
                    if (modalEl) {
                        // @ts-ignore
                        bootstrap.Modal.getOrCreateInstance(modalEl).hide();
                    }
                } else {
                    const err = await res.json();
                    this.errorMessage = "Error: " + (err.error || res.statusText);
                    this.confirming = false;
                }
            } catch (e) {
                this.errorMessage = "Network error: " + e;
                this.confirming = false;
            } finally {
                this.isDeleting = false;
            }
        }
    }));

    // 7. PRINT LAUNCHER LOGIC
    Alpine.data("printLauncher", () => ({
        /** @type {string} */
        selectedFile: '',
        /** @type {'laser' | 'cnc'} */
        jobMode: 'laser',
        /** @type {number|string} */
        laserPower: 100,
        /** @type {number|string} */
        exposure: 1,
        posX: 0,
        posY: 0,
        posZ: 0,
        singleFacet: false,
        isStarting: false,
        homeBeforePrint: false,
        useCustomStart: false,
        canEditAdvancedSettings: true,
        /** @type {'corrected' | 'uncorrected' | 'unknown'} */
        fileCorrectionStatus: 'unknown',
        /** @type {number | null} */
        fileExposures: null,
        /** @type {any} */
        fileMeta: null,
        hasPreview: false,
        previewUrl: '',

        get facetCorrectionOn() {
            if (this.fileMeta && 'facet_correction' in this.fileMeta) {
                return Boolean(this.fileMeta.facet_correction);
            }
            return this.fileCorrectionStatus === 'corrected';
        },

        get laneCorrectionOn() {
            return Boolean(this.fileMeta?.lane_correction);
        },

        get hasResistMeta() {
            return Boolean(this.fileMeta && 'positiveresist' in this.fileMeta);
        },

        get isPositiveResist() {
            return Boolean(this.fileMeta?.positiveresist);
        },

        get isGrayscale() {
            return Boolean(this.fileMeta?.grayscale);
        },

        get hasSweepEvents() {
            return Array.isArray(this.fileMeta?.sweep_events) && this.fileMeta.sweep_events.length > 0;
        },

        get sweepHasLaserPower() {
            if (!this.hasSweepEvents) return false;
            return this.fileMeta.sweep_events.some((e) => e && e.laserpower !== undefined && e.laserpower !== null);
        },

        get sweepSummary() {
            if (!this.hasSweepEvents) return '';
            const evs = this.fileMeta.sweep_events;
            const parts = [];
            const zs = evs.map((e) => Number(e.z_offset_mm)).filter((v) => !Number.isNaN(v));
            if (zs.length > 0) {
                const zMin = Math.min(...zs);
                const zMax = Math.max(...zs);
                parts.push('Z ' + zMin.toFixed(2) + '..' + zMax.toFixed(2) + ' mm');
            }
            const ps = evs.map((e) => Number(e.laserpower)).filter((v) => !Number.isNaN(v));
            if (ps.length > 0) {
                const pMin = Math.min(...ps);
                const pMax = Math.max(...ps);
                parts.push('PWM ' + pMin + '..' + pMax);
            }
            parts.push(evs.length + ' steps');
            return parts.join(' · ');
        },

        get fileDimensionSummary() {
            const w = Number(this.fileMeta?.width_mm);
            const h = Number(this.fileMeta?.height_mm);
            const lanes = Number(this.fileMeta?.lanes);
            if (!(w > 0 && h > 0)) return '';
            const base = w.toFixed(1) + ' × ' + h.toFixed(1) + ' mm';
            return lanes > 0 ? (base + ' · ' + lanes + ' lanes') : base;
        },

        get fileFacetSummary() {
            const facets = this.fileMeta?.facets;
            if (!this.facetCorrectionOn || !facets || typeof facets !== 'object') return '';
            const keys = Object.keys(facets).sort((a, b) => Number(a) - Number(b));
            if (keys.length === 0) return '';
            return keys.map((k) => {
                const f = facets[k] || {};
                const s = (Number(f.scan ?? 0) * 1000).toFixed(0);
                const o = (Number(f.orth ?? 0) * 1000).toFixed(0);
                return 'F' + (Number(k) + 1) + '(' + s + '/' + o + 'µm)';
            }).join(' ');
        },

        get fileLaneSummary() {
            const l = this.fileMeta?.lanes_cal;
            if (!this.laneCorrectionOn || !l || typeof l !== 'object') return '';
            return (
                'scan=' + Number(l.scan_scale ?? 1).toFixed(4) +
                ' step=' + Number(l.step_scale ?? 1).toFixed(4) +
                ' seam=' + (Number(l.seam_offset_mm ?? 0) * 1000).toFixed(0) + 'µm' +
                ' bidir=' + (Number(l.bidir_v_offset_mm ?? 0) * 1000).toFixed(0) + 'µm' +
                ' tilt=' + Number(l.tilt_deg ?? 90).toFixed(2) + '°'
            );
        },

        /** @param {string[]} files */
        syncSelectedFile(files) {
            const list = Array.isArray(files) ? files : [];
            if (list.length === 0) {
                this.selectedFile = '';
                return;
            }
            if (!this.selectedFile || !list.includes(this.selectedFile)) {
                this.selectedFile = list[0];
            }
            this.detectMode(this.selectedFile);
            this.$nextTick(() => {
                const select = /** @type {HTMLSelectElement | null} */ (this.$refs.fileSelect);
                if (select && select.value !== this.selectedFile) {
                    select.value = this.selectedFile;
                }
            });
        },

        init() {
            this.syncSelectedFile(Alpine.store('machine').files);

            this.$watch('$store.machine.files', (files) => {
                this.syncSelectedFile(files);
            });

            this.$watch('selectedFile', (value) => {
                // Typen dwingen naar string om "undefined" errors te voorkomen
                this.detectMode(String(value));
            });

            const modalEl = document.getElementById('printjobmodal');
            if (modalEl) {
                modalEl.addEventListener('show.bs.modal', () => {
                    if (this.selectedFile) {
                        this.loadFileMetadata(this.selectedFile);
                    }
                });
            }

            window.addEventListener('hexastorm:select-print-file', (ev) => {
                const file = ev instanceof CustomEvent ? ev.detail?.file : '';
                if (!file) return;
                this.selectedFile = file;
                this.detectMode(file);
                this.$nextTick(() => {
                    const select = /** @type {HTMLSelectElement | null} */ (this.$refs.fileSelect);
                    if (select) select.value = file;
                });
                const modalEl = document.getElementById('printjobmodal');
                if (modalEl) {
                    // @ts-ignore
                    bootstrap.Modal.getOrCreateInstance(modalEl).show();
                }
            });
        },

        /**
         * @param {string} filename 
         */
        async loadFileMetadata(filename) {
            if (!filename || typeof filename !== 'string') return;
            try {
                const res = await fetch('/api/files/meta?file=' + encodeURIComponent(filename));
                if (!res.ok) return;
                const payload = await res.json();
                if (this.selectedFile !== filename) return;

                this.fileMeta = payload.meta || null;
                this.hasPreview = Boolean(payload.has_preview);
                this.previewUrl = this.hasPreview
                    ? ('/api/files/preview?file=' + encodeURIComponent(filename) + '&t=' + Date.now())
                    : '';

                if (payload.type === 'gcode') {
                    this.jobMode = 'cnc';
                    this.canEditAdvancedSettings = false;
                    return;
                }

                this.jobMode = 'laser';
                const meta = payload.meta || {};
                const sp = Number(meta.line_spacing_um ?? 10.0);
                this.fileExposures = sp;
                const hasAnyCor = Boolean(meta.facet_correction || meta.lane_correction);
                if (hasAnyCor) {
                    this.fileCorrectionStatus = 'corrected';
                } else if (payload.format === 'hxp2' || meta.tagged) {
                    this.fileCorrectionStatus = 'uncorrected';
                } else {
                    this.fileCorrectionStatus = 'unknown';
                }

                this.canEditAdvancedSettings = !hasAnyCor;
                if (!this.canEditAdvancedSettings) {
                    this.exposure = sp;
                    this.singleFacet = false;
                }
            } catch (_) {
                // Keep filename fallback state if offline
            }
        },

        /**
         * @param {string} filename 
         */
        detectMode(filename) {
            // Fallback check voor het geval de runtime toch iets geks doorgeeft
            if (!filename || typeof filename !== 'string') return;

            this.fileMeta = null;
            this.hasPreview = false;
            this.previewUrl = '';

            const parts = filename.split('.');
            const ext = (parts.length > 1 ? parts.pop() : '')?.toLowerCase() || '';

            if (ext && ['gcode', 'nc', 'tap'].includes(ext)) {
                this.jobMode = 'cnc';
                this.canEditAdvancedSettings = false;
                this.fileCorrectionStatus = 'unknown';
                this.fileExposures = null;
            } else {
                this.jobMode = 'laser';
                const expMatch = filename.match(/_e(\d+)(?:\.\d+)?_(?:no|f|l|fl)?cor(?:\.pat)?$/i);
                this.fileExposures = expMatch ? Number(expMatch[1]) : null;
                if (/_nocor(?:\.pat)?$/i.test(filename)) {
                    this.fileCorrectionStatus = 'uncorrected';
                } else if (/_(?:f|l|fl)?cor(?:\.pat)?$/i.test(filename)) {
                    this.fileCorrectionStatus = 'corrected';
                } else {
                    this.fileCorrectionStatus = 'unknown';
                }
                const isUncorrectedSingleExp = /_e1(?:\.0)?_nocor(?:\.pat)?$/i.test(filename) || filename.includes('_e1.0_nocor') || filename.includes('_e1_nocor');
                this.canEditAdvancedSettings = isUncorrectedSingleExp;
                if (!isUncorrectedSingleExp) {
                    this.exposure = 1;
                    this.singleFacet = false;
                }
                this.loadFileMetadata(filename);
            }
        },

        async startPrint() {
            if (!this.selectedFile) {
                alert("Please select a file.");
                return;
            }

            this.isStarting = true;

            try {
                const payload = {
                    action: 'start',
                    file: this.selectedFile,
                    laserpower: Number(this.laserPower),
                    line_spacing_um: Number(this.exposure),
                    singlefacet: this.singleFacet,
                    home_before_print: this.homeBeforePrint,
                    use_custom_start: this.useCustomStart,
                    workspace_origin: [
                        Number(this.posX),
                        Number(this.posY),
                        Number(this.posZ)
                    ]
                };

                const res = await fetch('/print/control', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });

                if (!res.ok) throw new Error(res.statusText);

            } catch (err) {
                const message = err instanceof Error ? err.message : String(err);
                alert("Failed to start job: " + message);
            } finally {
                this.isStarting = false;
            }
        }
    }));

    // 7b. LIVE EXPOSURE PROGRESS OVERLAY
    Alpine.data("printPreview", () => ({
        loadedFile: '',
        hasPreview: false,
        previewUrl: '',
        lanes: 1,

        init() {
            const syncPreview = () => {
                // @ts-ignore
                const store = Alpine.store('machine');
                const printing = Boolean(store?.printing);
                const filename = String(store?.job?.filename || '');
                if (!printing || !filename || filename === 'no file name') {
                    this.loadedFile = '';
                    this.hasPreview = false;
                    this.previewUrl = '';
                    return;
                }
                if (filename !== this.loadedFile) {
                    this.loadPreview(filename);
                }
            };

            syncPreview();
            this.$watch('$store.machine.printing', () => syncPreview());
            this.$watch('$store.machine.job.filename', () => syncPreview());
        },

        /**
         * @param {string} filename
         */
        async loadPreview(filename) {
            this.loadedFile = filename;
            try {
                const res = await fetch('/api/files/meta?file=' + encodeURIComponent(filename));
                if (!res.ok) return;
                const payload = await res.json();
                if (this.loadedFile !== filename) return;
                this.lanes = Math.max(1, Number(payload.meta?.lanes || 1));
                this.hasPreview = Boolean(payload.has_preview);
                this.previewUrl = this.hasPreview
                    ? ('/api/files/preview?file=' + encodeURIComponent(filename) + '&t=' + Date.now())
                    : '';
            } catch (_) {
                this.hasPreview = false;
            }
        },

        get progressOverlay() {
            // @ts-ignore
            const job = Alpine.store('machine')?.job || {};
            const total = Math.max(0, Number(job.totallines || 0));
            const cur = Math.max(0, Number(job.currentline || 0));
            const lanes = Math.max(1, Number(this.lanes || 1));
            const laneW = 100.0 / lanes;
            if (total <= 0) {
                return {
                    exposedDoneStyle: { display: 'none' },
                    exposedCurStyle: { display: 'none' },
                    unexposedCurStyle: { display: 'none' },
                    unexposedRemStyle: {
                        position: 'absolute',
                        left: '0%',
                        top: '0%',
                        width: '100%',
                        height: '100%',
                        background: 'rgba(0, 0, 0, 0.74)',
                    },
                    laserBarStyle: { display: 'none' },
                    done: false,
                    label: 'Preparing exposure...',
                };
            }
            const done = cur >= total;
            const linesPerLane = total / lanes;
            const laneIdx = done
                ? (lanes - 1)
                : Math.min(lanes - 1, Math.floor(cur / linesPerLane));
            const laneFrac = done
                ? 1.0
                : Math.max(0, Math.min(1, (cur - laneIdx * linesPerLane) / linesPerLane));
            const isForward = (laneIdx % 2) === 0;

            const doneW = done ? 100.0 : (laneIdx * laneW);
            const curLeft = laneIdx * laneW;
            const expTop = isForward ? ((1.0 - laneFrac) * 100.0) : 0.0;
            const expH = laneFrac * 100.0;
            const unexpTop = isForward ? 0.0 : (laneFrac * 100.0);
            const unexpH = done ? 0.0 : Math.max(0, (1.0 - laneFrac) * 100.0);
            const remLeft = (laneIdx + 1) * laneW;
            const remW = done ? 0.0 : Math.max(0, 100.0 - remLeft);
            const laserTop = (isForward ? (1.0 - laneFrac) : laneFrac) * 100.0;

            return {
                exposedDoneStyle: doneW > 0
                    ? {
                        position: 'absolute',
                        left: '0%',
                        top: '0%',
                        width: doneW.toFixed(3) + '%',
                        height: '100%',
                        background: 'rgba(56, 189, 248, 0.14)',
                        borderRight: '1px solid rgba(56, 189, 248, 0.25)',
                    }
                    : { display: 'none' },
                exposedCurStyle: (!done && expH > 0)
                    ? {
                        position: 'absolute',
                        left: curLeft.toFixed(3) + '%',
                        top: expTop.toFixed(3) + '%',
                        width: laneW.toFixed(3) + '%',
                        height: expH.toFixed(3) + '%',
                        background: 'rgba(56, 189, 248, 0.14)',
                    }
                    : { display: 'none' },
                unexposedCurStyle: (!done && unexpH > 0)
                    ? {
                        position: 'absolute',
                        left: curLeft.toFixed(3) + '%',
                        top: unexpTop.toFixed(3) + '%',
                        width: laneW.toFixed(3) + '%',
                        height: unexpH.toFixed(3) + '%',
                        background: 'rgba(0, 0, 0, 0.74)',
                    }
                    : { display: 'none' },
                unexposedRemStyle: remW > 0
                    ? {
                        position: 'absolute',
                        left: remLeft.toFixed(3) + '%',
                        top: '0%',
                        width: remW.toFixed(3) + '%',
                        height: '100%',
                        background: 'rgba(0, 0, 0, 0.74)',
                    }
                    : { display: 'none' },
                laserBarStyle: !done
                    ? {
                        position: 'absolute',
                        left: curLeft.toFixed(3) + '%',
                        top: 'calc(' + laserTop.toFixed(3) + '% - 1.5px)',
                        width: laneW.toFixed(3) + '%',
                        height: '3px',
                        background: '#c084fc',
                        boxShadow: '0 0 8px 2px rgba(192, 132, 252, 0.85)',
                    }
                    : { display: 'none' },
                done,
                label: done
                    ? 'Exposure complete'
                    : ('Lane ' + (laneIdx + 1) + ' / ' + lanes + (isForward ? ' ↑' : ' ↓')),
            };
        }
    }));

    // 8. SETTINGS MODAL LOGIC
    Alpine.data("machineSettings", () => ({
        // Fully stubbed out so Alpine doesn't panic on initial render
        wifi_login: {
            hostname: '', essid: '', ap_password: '', ssid: '', password: '',
            static_enabled: false, static_ip: '', dnsmask: '', gateway_ip: '', primary_dns: ''
        },
        motors: {
            motor_globals: {},
            non_tmc_keys: [],
            x: { steps_mm: 0, microstep_resolution: 16, current: 0, homing_dir: -1, offset_mm: 0, min_mm: 0, max_mm: 200, direction_inverted: false, stallguard_threshold: 0, coolstep_threshold: 0 },
            y: { steps_mm: 0, microstep_resolution: 16, current: 0, homing_dir: -1, offset_mm: 0, min_mm: 0, max_mm: 200, direction_inverted: false, stallguard_threshold: 0, coolstep_threshold: 0 },
            z: { steps_mm: 0, microstep_resolution: 16, current: 0, homing_dir: -1, offset_mm: 0, min_mm: 0, max_mm: 100, direction_inverted: false, stallguard_threshold: 0, coolstep_threshold: 0 }
        },
        tools: {
            active: 'laser',
            linked: true,
            laser: { offset_x: 0, offset_y: 0, offset_z: 0 }
        },
        isTeachingOffset: false,
        teachOffsetMessage: '',
        teachOffsetError: '',
        calibration: {
            camera_position: [90.0, 0.0, 10.0],
            camera_position_axes: [true, false, true],
            camera_exposure_ms: 200,
            alignment_laser_power: 30,
            camera_frame: {
                rotation_deg: 0.0,
                orth_sign: 1,
                measured_scale_um_px: null,
                orthogonality_deg: null,
                calibrated: false
            },
            facets: /** @type {Record<string, {scan: number, orth: number}>} */ ({}),
            lanes: {
                scan_scale: 1.0,
                step_scale: 1.0,
                seam_offset_mm: 0.0,
                bidir_v_offset_mm: 0.0,
                tilt_deg: 90.0
            },
            last_report: /** @type {any} */ (null)
        },
        defaultprint: {
            lanewidth_correction: 0
        },

        get facetEntries() {
            const facets = this.calibration?.facets;
            if (!facets || typeof facets !== 'object') return [];
            return Object.keys(facets)
                .sort((a, b) => Number(a) - Number(b))
                .map((key) => {
                    const entry = facets[key] || { scan: 0, orth: 0 };
                    const idx = Number(key);
                    return {
                        key,
                        label: Number.isFinite(idx) ? 'F' + (idx + 1) : 'F' + key,
                        scan_um: Number(entry.scan ?? 0) * 1000.0,
                        orth_um: Number(entry.orth ?? 0) * 1000.0
                    };
                });
        },

        get hasLaneCalibration() {
            const l = this.calibration?.lanes;
            if (!l || typeof l !== 'object') return false;
            return (
                Math.abs((Number(l.scan_scale ?? 1.0)) - 1.0) > 1e-5 ||
                Math.abs((Number(l.step_scale ?? 1.0)) - 1.0) > 1e-5 ||
                Math.abs(Number(l.seam_offset_mm ?? 0.0)) > 1e-5 ||
                Math.abs(Number(l.bidir_v_offset_mm ?? 0.0)) > 1e-5 ||
                Math.abs((Number(l.tilt_deg ?? 90.0)) - 90.0) > 1e-4
            );
        },

        resetLaneCalibration() {
            this.calibration.lanes = {
                scan_scale: 1.0,
                step_scale: 1.0,
                seam_offset_mm: 0.0,
                bidir_v_offset_mm: 0.0,
                tilt_deg: 90.0
            };
        },
        isLoading: false,
        isSaving: false,
        saveStatus: '',
        saveMessage: '',

        /** * Automatically fetch settings from the backend when this component initializes 
         */
        async init() {
            this.isLoading = true;
            try {
                const res = await fetch('/api/settings');
                if (res.ok) {
                    const data = await res.json();

                    // Merge incoming data over the stubbed defaults
                    this.wifi_login = { ...this.wifi_login, ...data.wifi_login };
                    this.motors = { ...this.motors, ...data.motors };
                    if (data.tools) {
                        this.tools = {
                            ...this.tools,
                            ...data.tools,
                            laser: { ...this.tools.laser, ...(data.tools.laser || {}) }
                        };
                    }
                    if (data.calibration) {
                        this.calibration = {
                            ...this.calibration,
                            ...data.calibration,
                            lanes: {
                                ...this.calibration.lanes,
                                ...(data.calibration.lanes || {})
                            }
                        };
                    }
                    if (!Array.isArray(this.calibration.camera_position_axes) || this.calibration.camera_position_axes.length < 3) {
                        this.calibration.camera_position_axes = [true, false, true];
                    }
                    this.defaultprint = { ...this.defaultprint, ...data.defaultprint };
                } else {
                    console.error("Failed to load configuration");
                }
            } catch (err) {
                console.error("Network error loading settings:", err);
            } finally {
                this.isLoading = false;
            }

            const modalEl = document.getElementById('settingsModal');
            if (modalEl) {
                modalEl.addEventListener('show.bs.modal', () => {
                    // @ts-ignore
                    const storeCal = Alpine.store('machine')?.calibration;
                    if (storeCal?.camera_position) {
                        this.calibration.camera_position = [...storeCal.camera_position];
                    }
                    if (Array.isArray(storeCal?.camera_position_axes) && storeCal.camera_position_axes.length >= 3) {
                        this.calibration.camera_position_axes = storeCal.camera_position_axes.slice(0, 3).map(Boolean);
                    }
                    if (storeCal?.facets && typeof storeCal.facets === 'object') {
                        this.calibration.facets = JSON.parse(JSON.stringify(storeCal.facets));
                    }
                    if (storeCal?.lanes && typeof storeCal.lanes === 'object') {
                        this.calibration.lanes = {
                            scan_scale: 1.0,
                            step_scale: 1.0,
                            seam_offset_mm: 0.0,
                            bidir_v_offset_mm: 0.0,
                            tilt_deg: 90.0,
                            ...storeCal.lanes
                        };
                    }
                    if (storeCal && 'last_report' in storeCal) {
                        this.calibration.last_report = storeCal.last_report;
                    }
                    // @ts-ignore
                    const storeTools = Alpine.store('machine')?.tools;
                    if (storeTools) {
                        this.tools = {
                            ...this.tools,
                            ...storeTools,
                            laser: { ...this.tools.laser, ...(storeTools.laser || {}) }
                        };
                    }
                    this.teachOffsetMessage = '';
                    this.teachOffsetError = '';
                });
            }
        },

        async teachLaserOffset() {
            this.isTeachingOffset = true;
            this.teachOffsetMessage = '';
            this.teachOffsetError = '';
            try {
                const res = await fetch('/api/tools/teach_laser_offset', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({})
                });
                const data = await res.json();
                if (!res.ok) {
                    throw new Error(data?.error || res.statusText || 'Failed to teach laser offset');
                }
                // @ts-ignore
                Alpine.store('machine').update(data);
                if (data.tools) {
                    this.tools = {
                        ...this.tools,
                        ...data.tools,
                        laser: { ...this.tools.laser, ...(data.tools.laser || {}) }
                    };
                }
                const l = this.tools.laser;
                this.teachOffsetMessage = `Taught: X=${Number(l.offset_x).toFixed(3)}, Y=${Number(l.offset_y).toFixed(3)}, Z=${Number(l.offset_z).toFixed(3)} mm`;
            } catch (err) {
                this.teachOffsetError = err instanceof Error ? err.message : String(err);
            } finally {
                this.isTeachingOffset = false;
            }
        },

        /**
         * Toggle whether a camera axis [0=X, 1=Y, 2=Z] is active for Go to Camera Position
         * @param {number} idx
         */
        toggleCameraAxis(idx) {
            const cur = Array.isArray(this.calibration.camera_position_axes) && this.calibration.camera_position_axes.length >= 3
                ? this.calibration.camera_position_axes
                : [true, false, true];
            this.calibration.camera_position_axes = cur.slice(0, 3).map((v, i) => (i === idx ? !v : Boolean(v)));
        },

        /**
         * Save the modified settings back to the JSON file on the ESP32
         */
        async saveSettings() {
            this.isSaving = true;
            this.saveStatus = '';
            this.saveMessage = '';
            try {
                const res = await fetch('/api/settings', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        wifi_login: this.wifi_login,
                        motors: this.motors,
                        tools: this.tools,
                        calibration: this.calibration,
                        defaultprint: this.defaultprint
                    })
                });

                if (res.ok) {
                    const data = await res.json().catch(() => null);
                    // Keep Alpine global store in sync without overwriting runtime task fields
                    // @ts-ignore
                    const storeMachine = Alpine.store('machine');
                    storeMachine.calibration = {
                        ...storeMachine.calibration,
                        ...JSON.parse(JSON.stringify(this.calibration))
                    };
                    if (this.tools) {
                        storeMachine.tools = JSON.parse(JSON.stringify(this.tools));
                    }
                    this.saveStatus = 'saved';
                    this.saveMessage = (data?.message && data.message !== 'Settings saved')
                        ? data.message
                        : 'Saved. Network changes require a reboot.';
                    setTimeout(() => {
                        if (this.saveStatus === 'saved') {
                            this.saveStatus = '';
                            this.saveMessage = '';
                        }
                    }, 4000);
                } else {
                    const errData = await res.json().catch(() => null);
                    const detail = errData?.error || errData?.message || ('HTTP ' + res.status);
                    this.saveStatus = 'error';
                    this.saveMessage = 'Failed to save settings: ' + detail;
                }
            } catch (err) {
                this.saveStatus = 'error';
                this.saveMessage = 'Error saving settings: ' + (err instanceof Error ? err.message : String(err));
            } finally {
                this.isSaving = false;
            }
        },

        async factoryReset() {
            if (!confirm("WARNING: This will wipe all calibration and Wi-Fi data. Are you sure?")) return;

            try {
                await fetch('/api/settings/reset', { method: 'POST' });
                alert("Factory reset triggered. Rebooting...");
                setTimeout(() => window.location.reload(), 5000);
            } catch (err) {
                alert("Reset failed: " + err);
            }
        }
    }));

    Alpine.data('firmwareUpdater', () => ({
        currentVersion: 'Loading...',
        latestVersion: '',
        checking: false,
        checked: false,
        updateAvailable: false,
        isUpdating: false,
        errorMessage: '',

        /**
         * Automatically runs when Alpine initializes this component.
         * Silently fetches the current firmware version.
         */
        async init() {
            try {
                const response = await fetch('/api/system/update/check');
                if (response.ok) {
                    const data = await response.json();
                    this.currentVersion = data.current_version;
                } else {
                    this.currentVersion = 'Unknown';
                }
            } catch (e) {
                this.currentVersion = 'Unknown';
            }
        },

        async checkUpdate() {
            this.checking = true;
            this.errorMessage = '';
            this.checked = false;
            this.updateAvailable = false;

            try {
                const response = await fetch('/api/system/update/check');
                if (!response.ok) throw new Error('Failed to check for updates');

                const data = await response.json();
                this.currentVersion = data.current_version;
                this.latestVersion = data.latest_version;
                this.updateAvailable = data.update_available;
                this.checked = true;
            } catch (error) {
                this.errorMessage = "Could not reach the update server. Check Wi-Fi connection.";
            } finally {
                this.checking = false;
            }
        },

        /** @param {boolean} force */
        async applyUpdate(force = false) {
            const msg = force
                ? "Force a reinstall of the current firmware? The machine will be unresponsive for 1-2 minutes and will reboot automatically."
                : "Are you sure you want to update the firmware? The machine will be unresponsive for 1-2 minutes and will reboot automatically.";

            if (!confirm(msg)) {
                return;
            }

            this.isUpdating = true;
            this.errorMessage = '';

            try {
                const response = await fetch('/api/system/update/apply', {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json'
                    },
                    body: JSON.stringify({ force: force })
                });

                if (!response.ok) throw new Error('Failed to start update');

            } catch (error) {
                this.isUpdating = false;
                this.errorMessage = "Failed to trigger the update process.";
            }
        }
    }));

    // 8. CAMERA & CALIBRATION PANEL LOGIC
    Alpine.data("cameraPanel", () => {
        /** @type {Uint8ClampedArray | null} */
        let rawPixels = null;
        /** @type {Uint8ClampedArray | null} */
        let darkPixels = null;
        /** @type {Uint8Array | null} */
        let darkLut = null;
        /** @type {HTMLCanvasElement | null} */
        let offCanvas = null;
        /** @type {CanvasRenderingContext2D | null} */
        let offCtx = null;
        /** @type {ImageData | null} */
        let outImg = null;
        /** @type {{x: number, y: number, sl: number, st: number, moved: boolean} | null} */
        let dragStart = null;
        /** @type {number | null} */
        let autoTimer = null;
        let autoSeq = 0;

        const buildDarkLut = () => {
            const lut = new Uint8Array(256);
            for (let d = 0; d < 256; d++) {
                lut[d] = d > 12 ? Math.min(255, d + Math.ceil(d * 0.12) + 4) : d;
            }
            return lut;
        };

        /** @param {number} w @param {number} h */
        const getOffscreen = (w, h) => {
            if (!offCanvas) {
                offCanvas = document.createElement('canvas');
                offCtx = offCanvas.getContext('2d', { willReadFrequently: true });
            }
            if (offCanvas.width !== w || offCanvas.height !== h) {
                offCanvas.width = w;
                offCanvas.height = h;
            }
            return offCtx;
        };

        /** @param {Blob} blob */
        const decodeBlobPixels = async (blob) => {
            if (typeof createImageBitmap === 'function') {
                const bitmap = await createImageBitmap(blob);
                try {
                    const w = bitmap.width || 1600;
                    const h = bitmap.height || 1200;
                    const ctx = getOffscreen(w, h);
                    if (!ctx) throw new Error('Could not initialize 2D canvas context');
                    ctx.drawImage(bitmap, 0, 0);
                    return { w, h, pixels: ctx.getImageData(0, 0, w, h).data };
                } finally {
                    bitmap.close();
                }
            }
            return new Promise((resolve, reject) => {
                const url = URL.createObjectURL(blob);
                const img = new Image();
                img.onload = () => {
                    const w = img.naturalWidth || 1600;
                    const h = img.naturalHeight || 1200;
                    const ctx = getOffscreen(w, h);
                    if (!ctx) {
                        URL.revokeObjectURL(url);
                        reject(new Error('Could not initialize 2D canvas context'));
                        return;
                    }
                    ctx.drawImage(img, 0, 0);
                    const pixels = ctx.getImageData(0, 0, w, h).data;
                    URL.revokeObjectURL(url);
                    resolve({ w, h, pixels });
                };
                img.onerror = () => {
                    URL.revokeObjectURL(url);
                    reject(new Error('Failed to decode JPEG frame'));
                };
                img.src = url;
            });
        };

        /**
         * @param {Uint8ClampedArray} raw
         * @param {Uint8ClampedArray | null} dark
         * @param {Uint8Array | null} lut
         * @param {number} len
         */
        const estimateFloor = (raw, dark, lut, len) => {
            const histR = new Uint32Array(256);
            const histG = new Uint32Array(256);
            const histB = new Uint32Array(256);
            let samples = 0;
            for (let i = 0; i < len; i += 64) {
                let r = raw[i];
                let g = raw[i + 1];
                let b = raw[i + 2];
                if (dark && lut) {
                    const sr = lut[dark[i]];
                    const sg = lut[dark[i + 1]];
                    const sb = lut[dark[i + 2]];
                    r = r > sr ? r - sr : 0;
                    g = g > sg ? g - sg : 0;
                    b = b > sb ? b - sb : 0;
                }
                histR[r]++;
                histG[g]++;
                histB[b]++;
                samples++;
            }
            const target = Math.floor(samples * 0.96);
            /** @param {Uint32Array} hist */
            const pct = (hist) => {
                let acc = 0;
                for (let v = 0; v < 256; v++) {
                    acc += hist[v];
                    if (acc >= target) return v;
                }
                return 0;
            };
            const pad = dark ? 3 : 6;
            return [pct(histR) + pad, pct(histG) + pad, pct(histB) + pad];
        };

        const isCalibrationBusy = () => {
            // @ts-ignore
            return Boolean(Alpine.store('machine')?.calibration?.task?.running);
        };

        return {
            hasImage: false,
            hasDark: false,
            subtractDark: false,
            denoise: true,
            darkLoading: false,
            autoRefresh: false,
            refreshInterval: 2,
            loading: false,
            errorMsg: /** @type {string | null} */ (null),
            lastUpdated: 'Not yet captured',
            zoom: 1,
            boost: 1,
            measureMode: false,
            measurePts: /** @type {Array<{fx: number, fy: number, xPx: number, yPx: number}>} */ ([]),
            imgNaturalW: 1600,
            imgNaturalH: 1200,
            darkW: 0,
            darkH: 0,
            baseW: 586,
            baseH: 440,

            /** @param {number} idx */
            camAxisEnabled(idx) {
                // @ts-ignore
                const axes = Alpine.store('machine').calibration?.camera_position_axes;
                if (Array.isArray(axes) && axes.length >= 3) {
                    return Boolean(axes[idx]);
                }
                return idx !== 1;
            },

            /** @param {number} idx */
            toggleCamAxis(idx) {
                const nextAxes = [0, 1, 2].map((i) => (i === idx ? !this.camAxisEnabled(i) : this.camAxisEnabled(i)));
                // @ts-ignore
                const cal = Alpine.store('machine').calibration;
                if (cal) {
                    cal.camera_position_axes = nextAxes;
                }
                window.api.saveCameraPos(null, nextAxes);
            },

            saveCurrentCamPos() {
                // @ts-ignore
                const machine = Alpine.store('machine');
                const cur = machine.calibration?.camera_position || [90.0, 0.0, 10.0];
                const mpos = machine.mpos || [0.0, 0.0, 0.0];
                const axes = [0, 1, 2].map((i) => this.camAxisEnabled(i));
                const nextPos = [0, 1, 2].map((i) => (axes[i] ? mpos[i] : cur[i]));
                window.api.saveCameraPos(nextPos, axes);
            },

            updateBaseSize() {
                // @ts-ignore
                const vp = this.$refs.camViewport;
                const maxW = vp ? Math.max(240, vp.clientWidth - 20) : 640;
                const maxH = 440;
                const scale = Math.min(maxW / this.imgNaturalW, maxH / this.imgNaturalH);
                this.baseW = Math.max(120, Math.round(this.imgNaturalW * scale));
                this.baseH = Math.max(90, Math.round(this.imgNaturalH * scale));
            },

            /** @param {number} z */
            setZoom(z, focusFx = null, focusFy = null) {
                // @ts-ignore
                const vp = this.$refs.camViewport;
                const prevW = this.baseW * this.zoom;
                const prevH = this.baseH * this.zoom;
                let fx = focusFx;
                let fy = focusFy;
                if ((fx === null || fy === null) && vp && prevW > 0 && prevH > 0) {
                    // @ts-ignore
                    fx = Math.min(1, Math.max(0, (vp.scrollLeft + vp.clientWidth / 2) / prevW));
                    // @ts-ignore
                    fy = Math.min(1, Math.max(0, (vp.scrollTop + vp.clientHeight / 2) / prevH));
                }
                this.zoom = z;
                // @ts-ignore
                this.$nextTick(() => {
                    if (!vp) return;
                    if (z === 1) {
                        vp.scrollLeft = 0;
                        vp.scrollTop = 0;
                    } else if (fx !== null && fy !== null) {
                        const newW = this.baseW * z;
                        const newH = this.baseH * z;
                        vp.scrollLeft = Math.max(0, Math.round(fx * newW - vp.clientWidth / 2));
                        vp.scrollTop = Math.max(0, Math.round(fy * newH - vp.clientHeight / 2));
                    }
                });
            },

            resetView() {
                this.zoom = 1;
                this.boost = 1;
                // @ts-ignore
                this.$nextTick(() => {
                    // @ts-ignore
                    const vp = this.$refs.camViewport;
                    if (vp) {
                        vp.scrollLeft = 0;
                        vp.scrollTop = 0;
                    }
                });
            },

            pixelPitchUm() {
                return this.imgNaturalW >= 1200 ? 2.2 : 4.4;
            },

            /** @param {MouseEvent} event */
            startDrag(event) {
                if (this.measureMode || this.zoom <= 1 || event.button !== 0) return;
                // @ts-ignore
                const vp = this.$refs.camViewport;
                if (!vp) return;
                dragStart = {
                    x: event.clientX,
                    y: event.clientY,
                    sl: vp.scrollLeft,
                    st: vp.scrollTop,
                    moved: false
                };
            },

            /** @param {MouseEvent} event */
            onDrag(event) {
                if (!dragStart) return;
                // @ts-ignore
                const vp = this.$refs.camViewport;
                if (!vp) return;
                const dx = event.clientX - dragStart.x;
                const dy = event.clientY - dragStart.y;
                if (Math.abs(dx) > 3 || Math.abs(dy) > 3) {
                    dragStart.moved = true;
                }
                if (dragStart.moved) {
                    vp.scrollLeft = dragStart.sl - dx;
                    vp.scrollTop = dragStart.st - dy;
                }
            },

            endDrag() {
                if (dragStart && dragStart.moved) {
                    setTimeout(() => { dragStart = null; }, 0);
                } else {
                    dragStart = null;
                }
            },

            /** @param {MouseEvent} event */
            handleImageClick(event) {
                if (dragStart && dragStart.moved) return;
                // @ts-ignore
                const stage = this.$refs.camStage;
                if (!stage) return;
                const rect = stage.getBoundingClientRect();
                if (!rect.width || !rect.height) return;
                const fx = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width));
                const fy = Math.min(1, Math.max(0, (event.clientY - rect.top) / rect.height));
                if (this.measureMode) {
                    const pt = {
                        fx,
                        fy,
                        xPx: fx * this.imgNaturalW,
                        yPx: fy * this.imgNaturalH
                    };
                    this.measurePts = this.measurePts.length >= 2 ? [pt] : [...this.measurePts, pt];
                } else if (this.zoom === 1) {
                    // @ts-ignore
                    this.setZoom(4, fx, fy);
                }
            },

            measurementStats() {
                if (this.measurePts.length !== 2) return null;
                const [a, b] = this.measurePts;
                const pitch = this.pixelPitchUm();
                const dxUm = (b.xPx - a.xPx) * pitch;
                const dyUm = (b.yPx - a.yPx) * pitch;
                const distUm = Math.hypot(dxUm, dyUm);
                // @ts-ignore
                const cf = Alpine.store('machine')?.calibration?.camera_frame;
                const calibrated = Boolean(cf?.calibrated);
                let duUm = dxUm;
                let dvUm = dyUm;
                if (calibrated) {
                    const rad = (Number(cf.rotation_deg || 0) * Math.PI) / 180.0;
                    const c = Math.cos(rad);
                    const s = Math.sin(rad);
                    const osign = Number(cf.orth_sign || 1) < 0 ? -1 : 1;
                    duUm = dxUm * c + dyUm * s;
                    dvUm = osign * (-dxUm * s + dyUm * c);
                }
                return {
                    calibrated,
                    dxUm: dxUm.toFixed(1),
                    dyUm: dyUm.toFixed(1),
                    duUm: duUm.toFixed(1),
                    dvUm: dvUm.toFixed(1),
                    distUm: distUm.toFixed(1),
                    pass: distUm <= 30.0
                };
            },

            renderProcessed() {
                // @ts-ignore
                const canvas = this.$refs.camCanvas;
                const raw = rawPixels;
                if (!canvas || !raw) return;
                const w = this.imgNaturalW;
                const h = this.imgNaturalH;
                if (canvas.width !== w || canvas.height !== h) {
                    canvas.width = w;
                    canvas.height = h;
                }
                const ctx = canvas.getContext('2d');
                if (!ctx) return;
                if (!outImg || outImg.width !== w || outImg.height !== h) {
                    outImg = ctx.createImageData(w, h);
                }
                const dst = outImg.data;
                const n = raw.length;
                const useDark = Boolean(this.subtractDark && darkPixels && darkLut && this.darkW === w && this.darkH === h);
                const dark = useDark ? darkPixels : null;
                const lut = useDark ? darkLut : null;
                const gain = this.boost > 1 ? this.boost : 1;

                if (!this.denoise && !useDark && gain === 1) {
                    dst.set(raw);
                    ctx.putImageData(outImg, 0, 0);
                    return;
                }

                const applyDenoise = Boolean(this.denoise);
                const [fr, fg, fb] = applyDenoise ? estimateFloor(raw, dark, lut, n) : [0, 0, 0];
                const rowBytes = w * 4;
                const haloOff = rowBytes * 3;
                /** @param {number} off */
                const isHaloMagenta = (off) =>
                    (raw[off] - raw[off + 1]) > 20 && (raw[off + 2] - raw[off + 1]) > 20;

                for (let y = 0; y < h; y++) {
                    const rowOff = y * rowBytes;
                    const inY = y >= 3 && y < h - 3;
                    for (let x = 0; x < w; x++) {
                        const i = rowOff + x * 4;
                        let r = raw[i];
                        let g = raw[i + 1];
                        let b = raw[i + 2];

                        if (dark && lut) {
                            const sr = lut[dark[i]];
                            const sg = lut[dark[i + 1]];
                            const sb = lut[dark[i + 2]];
                            r = r > sr ? r - sr : 0;
                            g = g > sg ? g - sg : 0;
                            b = b > sb ? b - sb : 0;
                        }

                        if (applyDenoise) {
                            r = r > fr ? r - fr : 0;
                            g = g > fg ? g - fg : 0;
                            b = b > fb ? b - fb : 0;

                            if (r > 210 && g > 160 && b > 210 && inY && x >= 3 && x < w - 3 && (
                                isHaloMagenta(i - 12) ||
                                isHaloMagenta(i + 12) ||
                                isHaloMagenta(i - haloOff) ||
                                isHaloMagenta(i + haloOff)
                            )) {
                                r = 255;
                                g = 0;
                                b = 255;
                            } else {
                                const rUv = r > g ? r - g : 0;
                                const bUv = b > g ? b - g : 0;
                                const mn = rUv < bUv ? rUv : bUv;
                                const mx = rUv > bUv ? rUv : bUv;
                                if (mn >= 5 && mn * 5 >= mx) {
                                    r = rUv;
                                    g = 0;
                                    b = bUv;
                                } else {
                                    r = 0;
                                    g = 0;
                                    b = 0;
                                }
                            }
                        }

                        if (gain > 1) {
                            r = r * gain;
                            g = g * gain;
                            b = b * gain;
                            if (r > 255) r = 255;
                            if (g > 255) g = 255;
                            if (b > 255) b = 255;
                        }

                        dst[i] = r;
                        dst[i + 1] = g;
                        dst[i + 2] = b;
                        dst[i + 3] = 255;
                    }
                }
                ctx.putImageData(outImg, 0, 0);
            },

            async captureDark() {
                if (this.loading || this.darkLoading || isCalibrationBusy()) return;
                this.darkLoading = true;
                this.errorMsg = null;
                try {
                    /** @param {number} idx */
                    const fetchOne = async (idx) => {
                        const res = await fetch('/api/camera/snapshot?dark=1&i=' + idx + '&t=' + Date.now());
                        if (!res.ok) {
                            const txt = await res.text();
                            throw new Error(txt || ('Dark capture error (HTTP ' + res.status + ')'));
                        }
                        const blob = await res.blob();
                        return decodeBlobPixels(blob);
                    };
                    const d1 = await fetchOne(0);
                    const d2 = await fetchOne(1);
                    let combined = d2.pixels;
                    if (d1.w === d2.w && d1.h === d2.h && d1.pixels.length === d2.pixels.length) {
                        const len = d2.pixels.length;
                        combined = new Uint8ClampedArray(len);
                        for (let i = 0; i < len; i += 4) {
                            combined[i] = d1.pixels[i] > d2.pixels[i] ? d1.pixels[i] : d2.pixels[i];
                            combined[i + 1] = d1.pixels[i + 1] > d2.pixels[i + 1] ? d1.pixels[i + 1] : d2.pixels[i + 1];
                            combined[i + 2] = d1.pixels[i + 2] > d2.pixels[i + 2] ? d1.pixels[i + 2] : d2.pixels[i + 2];
                            combined[i + 3] = 255;
                        }
                    }
                    darkPixels = combined;
                    darkLut = buildDarkLut();
                    this.darkW = d2.w;
                    this.darkH = d2.h;
                    this.hasDark = true;
                    this.subtractDark = true;
                    if (this.hasImage) {
                        // @ts-ignore
                        this.$nextTick(() => this.renderProcessed());
                    }
                } catch (err) {
                    const message = err instanceof Error ? err.message : String(err);
                    this.errorMsg = 'Dark frame error: ' + (message || 'Could not reach server');
                } finally {
                    this.darkLoading = false;
                }
            },

            async refresh() {
                if (this.loading || isCalibrationBusy()) return;
                this.loading = true;
                this.errorMsg = null;
                try {
                    const res = await fetch('/api/camera/snapshot?t=' + Date.now());
                    if (!res.ok) {
                        if (res.status === 409) {
                            this.errorMsg = null;
                            return;
                        }
                        this.stopAuto();
                        const txt = await res.text();
                        const msg = txt || ('Camera error (HTTP ' + res.status + ')');
                        this.errorMsg = msg;
                        if (res.status >= 500) {
                            // @ts-ignore
                            Alpine.store('machine').update({
                                error_message: 'Camera/Hardware error: ' + msg
                            });
                        }
                        return;
                    }
                    const blob = await res.blob();
                    const decoded = await decodeBlobPixels(blob);
                    this.imgNaturalW = decoded.w;
                    this.imgNaturalH = decoded.h;
                    rawPixels = decoded.pixels;
                    this.hasImage = true;
                    this.updateBaseSize();
                    const now = new Date();
                    this.lastUpdated = now.toLocaleTimeString();
                    // @ts-ignore
                    this.$nextTick(() => this.renderProcessed());
                } catch (err) {
                    this.stopAuto();
                    const message = err instanceof Error ? err.message : String(err);
                    this.errorMsg = 'Connection error: ' + (message || 'Could not reach server');
                    // @ts-ignore
                    Alpine.store('machine').update({
                        error_message: 'Connection error: ' + (message || 'Could not reach controller')
                    });
                } finally {
                    this.loading = false;
                }
            },

            async rebootController() {
                if (!confirm('Reboot the Hexastorm controller?')) return;
                this.stopAuto();
                this.errorMsg = 'Rebooting controller... reloading in 10s';
                try {
                    const res = await fetch('/reset', { method: 'POST' });
                    if (!res.ok) {
                        this.errorMsg = 'Reboot request failed (HTTP ' + res.status + ')';
                        return;
                    }
                    setTimeout(() => window.location.reload(), 10000);
                } catch (err) {
                    const message = err instanceof Error ? err.message : String(err);
                    this.errorMsg = 'Reboot failed: ' + (message || 'Could not reach controller');
                }
            },

            toggleAuto() {
                this.autoRefresh = !this.autoRefresh;
                if (this.autoRefresh) {
                    this.startAuto();
                } else {
                    this.stopAuto();
                }
            },

            startAuto() {
                this.stopAuto();
                this.autoRefresh = true;
                const seq = autoSeq;
                const loop = async () => {
                    const t0 = performance.now();
                    await this.refresh();
                    if (!this.autoRefresh || seq !== autoSeq) return;
                    const intervalMs = Math.max(200, Number(this.refreshInterval || 2) * 1000);
                    const waitMs = Math.max(50, intervalMs - (performance.now() - t0));
                    autoTimer = window.setTimeout(loop, waitMs);
                };
                loop();
            },

            restartAuto() {
                if (this.autoRefresh) {
                    this.startAuto();
                }
            },

            stopAuto() {
                this.autoRefresh = false;
                autoSeq++;
                if (autoTimer !== null) {
                    clearTimeout(autoTimer);
                    autoTimer = null;
                }
            },

            destroy() {
                this.stopAuto();
                rawPixels = null;
                darkPixels = null;
                darkLut = null;
                outImg = null;
            }
        };
    });

    // 9. DEVELOPER TOOLS MODAL (LOGS, CONSOLE, FILES)
    Alpine.data("logViewer", () => {
        /** @type {number | null} */
        let pollTimer = null;
        /** @type {number | null} */
        let syncClockTimer = null;
        /** @type {AbortController | null} */
        let pollAbort = null;
        let consecutiveFails = 0;
        let lastSeq = 0;
        let modalOpen = false;
        let nextCmdId = 1;
        let filesInitialized = false;
        let initialBackfillDone = false;
        let lastSseAt = 0;
        /** @type {((ev: Event) => void) | null} */
        let onSseLogs = null;
        /** @type {((ev: Event) => void) | null} */
        let onSseHeartbeat = null;

        /** @param {string} text */
        async function copyTextToClipboard(text) {
            if (navigator.clipboard && window.isSecureContext) {
                await navigator.clipboard.writeText(text);
                return;
            }
            const ta = document.createElement('textarea');
            ta.value = text;
            ta.style.position = 'fixed';
            ta.style.left = '-9999px';
            document.body.appendChild(ta);
            ta.focus();
            ta.select();
            document.execCommand('copy');
            document.body.removeChild(ta);
        }

        return {
            activeTab: 'logs',

            // --- Logs state ---
            lines: /** @type {Array<{seq: number, text: string}>} */ ([]),
            autoPoll: true,
            autoScroll: true,
            loading: false,
            manualLoading: false,
            lastSyncAt: /** @type {number | null} */ (null),
            syncAgeSec: /** @type {number | null} */ (null),
            lastSyncTime: '',
            copied: false,
            errorMsg: /** @type {string | null} */ (null),

            // --- Console state ---
            cmdInput: '',
            cmdRunning: false,
            cmdHistory: /** @type {Array<string>} */ ([]),
            cmdHistIdx: -1,
            consoleEntries: /** @type {Array<{id: number, code: string, output: string, result: string | null, error: string | null}>} */ ([]),
            consoleCopied: false,

            // --- Files state ---
            filePath: '/',
            fileEntries: /** @type {Array<{name: string, path: string, is_dir: boolean, size: number}>} */ ([]),
            filesLoading: false,
            filesError: /** @type {string | null} */ (null),
            selectedFile: /** @type {{name: string, path: string, is_dir: boolean, size: number} | null} */ (null),
            fileContent: '',
            fileMeta: /** @type {{size: number, truncated: boolean, binary: boolean} | null} */ (null),
            fileCopied: false,

            init() {
                onSseLogs = (ev) => {
                    lastSseAt = Date.now();
                    this.markSynced(lastSseAt);
                    const detail = ev instanceof CustomEvent ? ev.detail : null;
                    if (detail) {
                        this.mergeLogs(detail.lines, detail.seq);
                    }
                };
                onSseHeartbeat = () => {
                    lastSseAt = Date.now();
                    this.markSynced(lastSseAt);
                };
                window.addEventListener('hexastorm:logs', onSseLogs);
                window.addEventListener('hexastorm:heartbeat', onSseHeartbeat);

                const modalEl = document.getElementById('logModal');
                if (!modalEl) return;
                modalEl.addEventListener('shown.bs.modal', () => {
                    modalOpen = true;
                    this.startSyncClock();
                    if (this.activeTab === 'logs') {
                        this.fetchLogs(false, !initialBackfillDone);
                        if (this.autoPoll) {
                            this.startPoll();
                        }
                    } else if (this.activeTab === 'files' && !filesInitialized) {
                        this.loadFiles(this.filePath);
                    }
                });
                modalEl.addEventListener('hidden.bs.modal', () => {
                    modalOpen = false;
                    this.stopPoll();
                    this.stopSyncClock();
                    if (pollAbort) {
                        pollAbort.abort();
                        pollAbort = null;
                    }
                });
            },

            /** @param {string} tab */
            setTab(tab) {
                this.activeTab = tab;
                if (tab === 'logs') {
                    if (modalOpen) {
                        this.fetchLogs(false, !initialBackfillDone);
                        if (this.autoPoll) {
                            this.startPoll();
                        }
                    }
                    return;
                }
                this.stopPoll();
                if (tab === 'files' && !filesInitialized) {
                    this.loadFiles(this.filePath);
                } else if (tab === 'console') {
                    // @ts-ignore
                    this.$nextTick(() => {
                        // @ts-ignore
                        const inp = this.$refs.consoleInput;
                        if (inp) inp.focus();
                    });
                }
            },

            /** @param {string} text */
            lineClass(text) {
                if (text.includes(' - ERROR - ') || text.includes(' - CRITICAL - ')) {
                    return 'text-danger';
                }
                if (text.includes(' - WARNING - ')) {
                    return 'text-warning';
                }
                if (text.includes(' - DEBUG - ')) {
                    return 'text-secondary';
                }
                return 'text-light';
            },

            /** @param {string} text */
            formatLogParts(text) {
                const match = /^(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+-\s+([^\s]+)\s+-\s+(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+-\s+(.*)$/.exec(text);
                if (!match) {
                    return {
                        parsed: false,
                        raw: text,
                        msgClass: this.lineClass(text)
                    };
                }
                const level = match[3];
                let levelClass = 'text-success fw-semibold';
                let msgClass = 'text-light';
                if (level === 'ERROR' || level === 'CRITICAL') {
                    levelClass = 'text-danger fw-bold';
                    msgClass = 'text-danger';
                } else if (level === 'WARNING') {
                    levelClass = 'text-warning fw-semibold';
                    msgClass = 'text-warning';
                } else if (level === 'DEBUG') {
                    levelClass = 'text-secondary';
                    msgClass = 'text-secondary';
                }
                return {
                    parsed: true,
                    ts: match[1],
                    mod: match[2],
                    level,
                    msg: match[4],
                    levelClass,
                    msgClass
                };
            },

            scrollToBottom() {
                if (!this.autoScroll) return;
                // @ts-ignore
                this.$nextTick(() => {
                    // @ts-ignore
                    const box = this.$refs.logBox;
                    if (box) {
                        box.scrollTop = box.scrollHeight;
                    }
                });
            },

            scrollConsoleToBottom() {
                // @ts-ignore
                this.$nextTick(() => {
                    // @ts-ignore
                    const box = this.$refs.consoleBox;
                    if (box) {
                        box.scrollTop = box.scrollHeight;
                    }
                });
            },

            updateSyncAge() {
                this.syncAgeSec = this.lastSyncAt
                    ? Math.max(0, Math.floor((Date.now() - this.lastSyncAt) / 1000))
                    : null;
            },

            startSyncClock() {
                this.stopSyncClock();
                this.updateSyncAge();
                syncClockTimer = window.setInterval(() => {
                    this.updateSyncAge();
                }, 1000);
            },

            stopSyncClock() {
                if (syncClockTimer !== null) {
                    clearInterval(syncClockTimer);
                    syncClockTimer = null;
                }
            },

            /** @param {number} nowMs */
            markSynced(nowMs) {
                consecutiveFails = 0;
                this.errorMsg = null;
                this.lastSyncAt = nowMs;
                this.syncAgeSec = 0;
                this.lastSyncTime = new Date(nowMs).toLocaleTimeString([], { hour12: false });
            },

            /**
             * @param {Array<{seq: number, text: string}> | unknown} incoming
             * @param {number | unknown=} serverSeq
             */
            mergeLogs(incoming, serverSeq) {
                const arr = Array.isArray(incoming) ? incoming : [];
                const bySeq = new Map();
                for (const item of this.lines) {
                    if (item && typeof item.seq === 'number') {
                        bySeq.set(item.seq, item);
                    }
                }
                let added = 0;
                for (const item of arr) {
                    if (item && typeof item.seq === 'number') {
                        if (!bySeq.has(item.seq)) added++;
                        bySeq.set(item.seq, item);
                    }
                }
                if (added > 0) {
                    const sorted = Array.from(bySeq.values()).sort((a, b) => a.seq - b.seq);
                    this.lines = sorted.length > 500 ? sorted.slice(-500) : sorted;
                    lastSeq = this.lines[this.lines.length - 1].seq;
                    this.scrollToBottom();
                }
                if (typeof serverSeq === 'number' && serverSeq > lastSeq) {
                    lastSeq = serverSeq;
                }
            },

            /**
             * @param {boolean=} manual
             * @param {boolean=} forceFull
             */
            async fetchLogs(manual = false, forceFull = false) {
                if (manual && pollAbort) {
                    pollAbort.abort();
                    pollAbort = null;
                } else if (!manual && this.loading) {
                    return;
                }

                this.loading = true;
                if (manual) {
                    this.manualLoading = true;
                    this.errorMsg = null;
                }

                const controller = new AbortController();
                pollAbort = controller;
                const timeoutId = window.setTimeout(() => controller.abort(), 6000);
                const since = forceFull ? 0 : lastSeq;

                try {
                    const res = await fetch('/api/logs?since=' + since, { signal: controller.signal });
                    if (!res.ok) {
                        consecutiveFails++;
                        this.errorMsg = 'Failed to fetch logs (HTTP ' + res.status + ')';
                        return;
                    }
                    const data = await res.json();
                    initialBackfillDone = true;
                    this.markSynced(Date.now());
                    this.mergeLogs(data.lines, data.seq);
                } catch (err) {
                    if (err && typeof err === 'object' && 'name' in err && err.name === 'AbortError') {
                        if (manual && pollAbort === controller) {
                            this.errorMsg = 'Log request timed out (controller busy)';
                        } else if (!manual) {
                            consecutiveFails++;
                            if (consecutiveFails >= 3) {
                                this.errorMsg = 'Controller busy — waiting for response...';
                            }
                        }
                    } else {
                        consecutiveFails++;
                        const message = err instanceof Error ? err.message : String(err);
                        this.errorMsg = 'Log fetch failed: ' + (message || 'Could not reach controller');
                    }
                } finally {
                    clearTimeout(timeoutId);
                    if (pollAbort === controller) {
                        pollAbort = null;
                        this.loading = false;
                    }
                    if (manual) {
                        this.manualLoading = false;
                    }
                }
            },

            async copyLogs() {
                const text = this.lines.map((entry) => entry.text).join('\n');
                if (!text) return;
                try {
                    await copyTextToClipboard(text);
                    this.copied = true;
                    setTimeout(() => { this.copied = false; }, 2000);
                } catch (err) {
                    const message = err instanceof Error ? err.message : String(err);
                    this.errorMsg = 'Copy failed: ' + (message || 'Clipboard unavailable');
                }
            },

            async clearLogs() {
                this.errorMsg = null;
                try {
                    const res = await fetch('/api/logs/clear', { method: 'POST' });
                    if (res.ok) {
                        const data = await res.json();
                        this.lines = [];
                        if (typeof data.seq === 'number') {
                            lastSeq = data.seq;
                        }
                    }
                } catch (err) {
                    const message = err instanceof Error ? err.message : String(err);
                    this.errorMsg = 'Clear failed: ' + (message || 'Could not reach controller');
                }
            },

            togglePoll() {
                this.autoPoll = !this.autoPoll;
                if (this.autoPoll && this.activeTab === 'logs' && modalOpen) {
                    this.fetchLogs();
                    this.startPoll();
                } else {
                    this.stopPoll();
                }
            },

            startPoll() {
                this.stopPoll();
                pollTimer = window.setInterval(() => {
                    if (modalOpen && this.activeTab === 'logs' && (!initialBackfillDone || (Date.now() - lastSseAt) >= 4500)) {
                        this.fetchLogs();
                    }
                }, 5000);
            },

            stopPoll() {
                if (pollTimer !== null) {
                    clearInterval(pollTimer);
                    pollTimer = null;
                }
            },

            // --- Console methods ---
            /** @param {string=} overrideCode */
            async runCommand(overrideCode) {
                if (this.cmdRunning) return;
                const raw = typeof overrideCode === 'string' ? overrideCode : this.cmdInput;
                const code = raw.trim();
                if (!code) return;

                if (typeof overrideCode !== 'string') {
                    this.cmdInput = '';
                }
                if (this.cmdHistory.length === 0 || this.cmdHistory[this.cmdHistory.length - 1] !== code) {
                    this.cmdHistory.push(code);
                    if (this.cmdHistory.length > 50) {
                        this.cmdHistory = this.cmdHistory.slice(-50);
                    }
                }
                this.cmdHistIdx = this.cmdHistory.length;

                this.cmdRunning = true;
                try {
                    const res = await fetch('/api/debug/exec', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ code })
                    });
                    const data = await res.json().catch(() => ({}));
                    if (!res.ok) {
                        this.consoleEntries.push({
                            id: nextCmdId++,
                            code,
                            output: '',
                            result: null,
                            error: data.error || ('HTTP ' + res.status)
                        });
                    } else {
                        this.consoleEntries.push({
                            id: nextCmdId++,
                            code,
                            output: data.output || '',
                            result: data.result !== undefined ? data.result : null,
                            error: data.error || null
                        });
                    }
                } catch (err) {
                    const message = err instanceof Error ? err.message : String(err);
                    this.consoleEntries.push({
                        id: nextCmdId++,
                        code,
                        output: '',
                        result: null,
                        error: 'Request failed: ' + (message || 'Could not reach controller')
                    });
                } finally {
                    this.cmdRunning = false;
                    if (this.consoleEntries.length > 100) {
                        this.consoleEntries = this.consoleEntries.slice(-100);
                    }
                    this.scrollConsoleToBottom();
                }
            },

            /**
             * @param {number} dir
             * @param {KeyboardEvent} ev
             */
            historyNav(dir, ev) {
                if (this.cmdInput.includes('\n')) return;
                if (this.cmdHistory.length === 0) return;
                ev.preventDefault();
                if (this.cmdHistIdx < 0 || this.cmdHistIdx > this.cmdHistory.length) {
                    this.cmdHistIdx = this.cmdHistory.length;
                }
                const next = this.cmdHistIdx + dir;
                if (next < 0) return;
                if (next >= this.cmdHistory.length) {
                    this.cmdHistIdx = this.cmdHistory.length;
                    this.cmdInput = '';
                    return;
                }
                this.cmdHistIdx = next;
                this.cmdInput = this.cmdHistory[next];
            },

            async copyConsole() {
                if (this.consoleEntries.length === 0) return;
                const blocks = this.consoleEntries.map((item) => {
                    const parts = ['>>> ' + item.code];
                    if (item.output) parts.push(item.output.replace(/\n$/, ''));
                    if (item.result !== null && item.result !== undefined) parts.push(item.result);
                    if (item.error) parts.push(item.error);
                    return parts.join('\n');
                });
                try {
                    await copyTextToClipboard(blocks.join('\n\n'));
                    this.consoleCopied = true;
                    setTimeout(() => { this.consoleCopied = false; }, 2000);
                } catch (_err) {
                    // ignore clipboard failure
                }
            },

            clearConsole() {
                this.consoleEntries = [];
            },

            // --- File browser methods ---
            /** @param {string=} path */
            async loadFiles(path) {
                const target = path || '/';
                this.filesLoading = true;
                this.filesError = null;
                try {
                    const res = await fetch('/api/debug/files?path=' + encodeURIComponent(target));
                    const data = await res.json().catch(() => ({}));
                    if (!res.ok) {
                        this.filesError = data.error || ('Failed to list files (HTTP ' + res.status + ')');
                        return;
                    }
                    filesInitialized = true;
                    this.filePath = data.path || target;
                    this.fileEntries = Array.isArray(data.entries) ? data.entries : [];
                } catch (err) {
                    const message = err instanceof Error ? err.message : String(err);
                    this.filesError = 'Directory load failed: ' + (message || 'Could not reach controller');
                } finally {
                    this.filesLoading = false;
                }
            },

            openParentDir() {
                if (this.filePath === '/' || !this.filePath) return;
                const parts = this.filePath.split('/').filter(Boolean);
                parts.pop();
                this.loadFiles('/' + parts.join('/'));
            },

            /** @param {{name: string, path: string, is_dir: boolean, size: number}} entry */
            async openFile(entry) {
                this.selectedFile = entry;
                this.fileContent = '';
                this.fileMeta = null;
                this.filesError = null;
                this.fileCopied = false;
                try {
                    const res = await fetch('/api/debug/file?path=' + encodeURIComponent(entry.path));
                    const data = await res.json().catch(() => ({}));
                    if (!res.ok) {
                        this.filesError = data.error || ('Failed to read file (HTTP ' + res.status + ')');
                        return;
                    }
                    this.fileMeta = {
                        size: typeof data.size === 'number' ? data.size : entry.size,
                        truncated: Boolean(data.truncated),
                        binary: Boolean(data.binary)
                    };
                    this.fileContent = data.content || '';
                } catch (err) {
                    const message = err instanceof Error ? err.message : String(err);
                    this.filesError = 'File read failed: ' + (message || 'Could not reach controller');
                }
            },

            async copyFileContent() {
                if (!this.fileContent) return;
                try {
                    await copyTextToClipboard(this.fileContent);
                    this.fileCopied = true;
                    setTimeout(() => { this.fileCopied = false; }, 2000);
                } catch (err) {
                    const message = err instanceof Error ? err.message : String(err);
                    this.filesError = 'Copy failed: ' + (message || 'Clipboard unavailable');
                }
            },

            destroy() {
                this.stopPoll();
                this.stopSyncClock();
                if (pollAbort) {
                    pollAbort.abort();
                    pollAbort = null;
                }
                if (onSseLogs) {
                    window.removeEventListener('hexastorm:logs', onSseLogs);
                    onSseLogs = null;
                }
                if (onSseHeartbeat) {
                    window.removeEventListener('hexastorm:heartbeat', onSseHeartbeat);
                    onSseHeartbeat = null;
                }
            }
        };
    });
});

// --- SERVER SENT EVENTS (SSE) ---

/** @type {EventSource | null} */
let stateSocket = null;
let sseFailures = 0;

function initializeSocket() {
    if (stateSocket && stateSocket.readyState !== EventSource.CLOSED) return;

    stateSocket = new EventSource('/state');

    stateSocket.onopen = () => {
        sseFailures = 0;
        // @ts-ignore
        if (window.Alpine?.store('machine')) {
            // @ts-ignore
            Alpine.store('machine').connected = true;
        }
    };

    stateSocket.onmessage = (event) => {
        sseFailures = 0;
        // @ts-ignore
        if (window.Alpine?.store('machine')) {
            // @ts-ignore
            Alpine.store('machine').connected = true;
        }
        window.dispatchEvent(new CustomEvent('hexastorm:heartbeat'));
        if (event.type === 'ping' || event.data === 'ping') return;

        const data = JSON.parse(event.data);
        // @ts-ignore
        Alpine.store('machine').update(data);
    };

    stateSocket.addEventListener('logs', (event) => {
        sseFailures = 0;
        try {
            const detail = JSON.parse(event.data);
            window.dispatchEvent(new CustomEvent('hexastorm:logs', { detail }));
            window.dispatchEvent(new CustomEvent('hexastorm:heartbeat'));
        } catch (_err) {
            // ignore malformed SSE log payload
        }
    });

    stateSocket.onerror = (_err) => {
        sseFailures++;
        // @ts-ignore
        if (window.Alpine?.store('machine')) {
            // @ts-ignore
            Alpine.store('machine').connected = false;
        }
        console.log(`SSE connection lost (${sseFailures}), retrying in 2s...`);
        if (sseFailures === 3) {
            // @ts-ignore
            Alpine.store('machine').update({
                error_message: 'Connection to Hexastorm controller lost (system may have crashed or rebooted). Check power/USB or try Reboot.'
            });
        }
        if (stateSocket) stateSocket.close();
        setTimeout(initializeSocket, 2000);
    };
}

// Start SSE connection and attach modal listeners on window load
window.addEventListener("load", () => {
    initializeSocket();

    const errorModalEl = document.getElementById('jobErrorModal');
    if (errorModalEl) {
        errorModalEl.addEventListener('hidden.bs.modal', () => {
            // @ts-ignore
            if (window.api && window.api.clearError) {
                window.api.clearError();
            }
        });
    }
});