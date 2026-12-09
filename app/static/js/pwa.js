/* Registers the Stockly service worker. Browsers allow this only over HTTPS or on localhost. */
(function () {
    "use strict";
    var script = document.currentScript;
    var swUrl = (script && script.dataset.swUrl) || "/sw.js";
    if (!("serviceWorker" in navigator) || !window.isSecureContext) {
        return;
    }
    window.addEventListener("load", function () {
        navigator.serviceWorker.register(swUrl).catch(function (error) {
            console.warn("Stockly: service worker was not registered", error);
        });
    });
})();
