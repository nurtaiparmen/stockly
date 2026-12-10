/* Stockly camera barcode scanner.
 *
 * Any button with data-scan-target="<input id>" opens the scanner modal. A read barcode fills that input;
 * with data-scan-submit="true" the input's form is submitted too, so lookup forms go through the normal
 * /products/lookup flow (exact barcode -> product card, otherwise search results).
 *
 * Decoding: html5-qrcode (vendored, loaded on first use). It uses the browser's native BarcodeDetector
 * where available (Chrome on Android) and falls back to its built-in ZXing decoder elsewhere (iOS Safari).
 * Without a camera, permission or HTTPS the user gets a clear message and types / uses a USB scanner instead.
 */
(function () {
    "use strict";

    var MESSAGES = {
        insecure: "Камера доступна только по защищённому адресу (https://) или на localhost. " +
            "Введите штрихкод вручную или USB-сканером.",
        unsupported: "Этот браузер не даёт доступ к камере. Откройте Stockly в свежей версии Chrome или Safari " +
            "или введите штрихкод вручную / USB-сканером.",
        denied: "Нет разрешения на камеру. Разрешите доступ к камере для этого сайта в настройках браузера " +
            "и попробуйте снова — или введите штрихкод вручную.",
        noCamera: "Камера не найдена. Введите штрихкод вручную или USB-сканером.",
        busy: "Камера занята другим приложением. Закройте его и попробуйте снова.",
        loadFailed: "Не удалось загрузить модуль сканера. Проверьте соединение и попробуйте снова.",
        generic: "Не удалось включить камеру. Введите штрихкод вручную или USB-сканером."
    };
    var STATUS_READY = "Наведите камеру на штрихкод — он считается автоматически.";
    var STATUS_STARTING = "Включаем камеру…";

    var modalEl = document.getElementById("scanner-modal");
    if (!modalEl || typeof bootstrap === "undefined") {
        return;
    }
    var modal = bootstrap.Modal.getOrCreateInstance(modalEl);
    var statusEl = document.getElementById("scanner-status");
    var errorEl = document.getElementById("scanner-error");
    var manualBtn = document.getElementById("scanner-manual");
    var retryBtn = document.getElementById("scanner-retry");
    // Problems a second attempt can fix (permission given meanwhile, camera freed, network back).
    var RETRYABLE = {denied: true, noCamera: true, busy: true, loadFailed: true, generic: true};

    var state = {target: null, submit: false, scanner: null, handled: false, open: false, focusTarget: false};
    var libraryPromise = null;

    function cameraProblem() {
        if (!window.isSecureContext) {
            return "insecure";
        }
        if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
            return "unsupported";
        }
        return null;
    }

    function classify(error) {
        var text = String((error && (error.name || "")) + " " + (error && error.message ? error.message : error));
        if (/LoadError/.test(text)) return "loadFailed";
        if (/NotAllowed|Permission|denied/i.test(text)) return "denied";
        if (/NotFound|DevicesNotFound|Overconstrained|no camera/i.test(text)) return "noCamera";
        if (/NotReadable|TrackStart|Could not start/i.test(text)) return "busy";
        if (/secure|https/i.test(text)) return "insecure";
        if (/not supported|getUserMedia/i.test(text)) return "unsupported";
        return "generic";
    }

    function showError(key) {
        errorEl.textContent = MESSAGES[key] || MESSAGES.generic;
        errorEl.dataset.reason = key;
        errorEl.classList.remove("d-none");
        statusEl.classList.add("d-none");
        if (retryBtn) {
            retryBtn.classList.toggle("d-none", !RETRYABLE[key]);
        }
    }

    function resetUi() {
        errorEl.textContent = "";
        errorEl.removeAttribute("data-reason");
        errorEl.classList.add("d-none");
        statusEl.textContent = STATUS_STARTING;
        statusEl.classList.remove("d-none");
        if (retryBtn) {
            retryBtn.classList.add("d-none");
        }
    }

    function loadLibrary() {
        if (window.__Html5QrcodeLibrary__) {
            return Promise.resolve(window.__Html5QrcodeLibrary__);
        }
        if (!libraryPromise) {
            libraryPromise = new Promise(function (resolve, reject) {
                var script = document.createElement("script");
                script.src = modalEl.dataset.libraryUrl;
                script.async = true;
                script.onload = function () {
                    if (window.__Html5QrcodeLibrary__) {
                        resolve(window.__Html5QrcodeLibrary__);
                    } else {
                        reject({name: "LoadError"});
                    }
                };
                script.onerror = function () {
                    script.remove();
                    reject({name: "LoadError"});
                };
                document.head.appendChild(script);
            }).catch(function (error) {
                libraryPromise = null; // allow a retry next time
                throw error;
            });
        }
        return libraryPromise;
    }

    function scanBox(viewWidth, viewHeight) {
        // A wide, low box suits 1D barcodes (EAN/UPC) best.
        var width = Math.floor(Math.min(viewWidth * 0.9, 420));
        var height = Math.floor(Math.min(viewHeight * 0.6, width * 0.55));
        return {width: Math.max(width, 80), height: Math.max(height, 60)};
    }

    function stopScanner() {
        var scanner = state.scanner;
        state.scanner = null;
        if (!scanner) {
            return Promise.resolve();
        }
        var stopping = scanner.isScanning ? scanner.stop() : Promise.resolve();
        return stopping.then(function () {
            scanner.clear();
        }).catch(function () {
            /* camera already released */
        });
    }

    function startScanner() {
        var problem = cameraProblem();
        if (problem) {
            showError(problem);
            return;
        }
        loadLibrary().then(function (lib) {
            if (!state.open) {
                return;
            }
            var formats = lib.Html5QrcodeSupportedFormats;
            var scanner = new lib.Html5Qrcode("scanner-region", {
                verbose: false,
                formatsToSupport: [
                    formats.EAN_13, formats.EAN_8, formats.UPC_A, formats.UPC_E,
                    formats.CODE_128, formats.CODE_39, formats.ITF
                ],
                experimentalFeatures: {useBarCodeDetectorIfSupported: true}
            });
            state.scanner = scanner;
            return scanner.start(
                {facingMode: "environment"},
                {fps: 10, qrbox: scanBox},
                onDecoded,
                function () { /* no barcode in this frame yet */ }
            ).then(function () {
                if (!state.open) {
                    return stopScanner();
                }
                statusEl.textContent = STATUS_READY;
            });
        }).catch(function (error) {
            stopScanner();
            if (state.open) {
                showError(classify(error));
            }
        });
    }

    function onDecoded(decodedText) {
        if (state.handled) {
            return;
        }
        var code = String(decodedText || "").trim();
        if (!code) {
            return;
        }
        state.handled = true;
        if (navigator.vibrate) {
            navigator.vibrate(80);
        }
        statusEl.textContent = "Считано: " + code;
        var target = state.target;
        var submit = state.submit;
        stopScanner().then(function () {
            target.value = code;
            target.dispatchEvent(new Event("input", {bubbles: true}));
            target.dispatchEvent(new Event("change", {bubbles: true}));
            modal.hide();
            if (submit && target.form) {
                if (typeof target.form.requestSubmit === "function") {
                    target.form.requestSubmit();
                } else {
                    target.form.submit();
                }
            } else {
                state.focusTarget = true;
            }
        });
    }

    document.addEventListener("click", function (event) {
        var button = event.target.closest("[data-scan-target]");
        if (!button) {
            return;
        }
        var target = document.getElementById(button.dataset.scanTarget);
        if (!target) {
            return;
        }
        event.preventDefault();
        state.target = target;
        state.submit = button.dataset.scanSubmit === "true";
        state.handled = false;
        state.focusTarget = false;
        resetUi();
        modal.show();
    });

    modalEl.addEventListener("shown.bs.modal", function () {
        state.open = true;
        startScanner();
    });

    modalEl.addEventListener("hide.bs.modal", function () {
        state.open = false;
        stopScanner();
    });

    modalEl.addEventListener("hidden.bs.modal", function () {
        if (state.focusTarget && state.target) {
            state.target.focus();
        }
        state.focusTarget = false;
    });

    if (retryBtn) {
        retryBtn.addEventListener("click", function () {
            if (!state.open) {
                return;
            }
            stopScanner().then(function () {
                resetUi();
                startScanner();
            });
        });
    }

    manualBtn.addEventListener("click", function () {
        state.focusTarget = true;
        modal.hide();
    });
})();
