/* Invoice preview: Screenshot Mode + Save as Image (2026-12-16).
 *
 * Screenshot Mode hides the toolbar and fits the whole invoice on the screen
 * (nothing is cut or omitted: the sheet is scaled down, never clipped). It tries
 * a few layout widths and keeps the one that gives the biggest text.
 * Save as Image downloads / shares /bookings/<id>/invoice.png (high resolution,
 * same layout as the PDF).
 */
(function (root) {
  var LAYOUT_WIDTHS = [0, 430, 520, 640, 794]; // 0 = the screen width itself
  var SMALL_TEXT_SCALE = 0.55;

  function bestFit(availW, availH, measureHeight) {
    var best = null;
    var widths = [];
    LAYOUT_WIDTHS.forEach(function (w) {
      var width = w === 0 ? availW : w;
      if (width >= availW - 1 && widths.indexOf(width) === -1) widths.push(width);
    });
    if (!widths.length) widths.push(availW);
    widths.forEach(function (width) {
      var height = measureHeight(width);
      if (!height) return;
      var scale = Math.min(availW / width, availH / height, 1);
      if (!best || scale > best.scale + 0.001) {
        best = { width: width, height: height, scale: scale };
      }
    });
    return best;
  }

  function init() {
    if (typeof document === "undefined") return;
    var body = document.body;
    var sheet = document.querySelector(".invoice-sheet");
    var frame = document.querySelector(".invoice-sheet-frame");
    var toggle = document.querySelector("[data-screenshot-mode-toggle]");
    var exitBtn = document.querySelector("[data-screenshot-mode-exit]");
    if (!sheet || !frame || !toggle) return;

    var toast = document.createElement("div");
    toast.className = "invoice-screenshot-toast";
    toast.hidden = true;
    body.appendChild(toast);

    var cleanTimer = null;
    var lastFit = null;

    function measure(width) {
      sheet.style.width = width + "px";
      sheet.style.transform = "none";
      return sheet.offsetHeight;
    }

    function fit() {
      if (!body.classList.contains("invoice-screenshot-mode")) return;
      var availW = frame.clientWidth;
      var availH = frame.clientHeight;
      if (!availW || !availH) return;
      var result = bestFit(availW, availH, measure);
      if (!result) return;
      sheet.style.width = result.width + "px";
      sheet.style.left = Math.max(0, (availW - result.width * result.scale) / 2) + "px";
      sheet.style.transform = "scale(" + result.scale + ")";
      body.setAttribute("data-screenshot-scale", result.scale.toFixed(3));
      lastFit = result;
    }

    function showControls(text) {
      body.classList.remove("invoice-screenshot-clean");
      if (text) {
        toast.textContent = text;
        toast.hidden = false;
      }
      clearTimeout(cleanTimer);
      cleanTimer = setTimeout(function () {
        body.classList.add("invoice-screenshot-clean");
      }, 2500);
    }

    function enter() {
      body.classList.add("invoice-screenshot-mode");
      window.scrollTo(0, 0);
      fit();
      var small = lastFit && lastFit.scale < SMALL_TEXT_SCALE;
      showControls(
        small
          ? "Text is small on this screen — use Save as Image for a sharp, zoomable copy."
          : "Take the screenshot now. Tap the screen to show Exit."
      );
    }

    function exit() {
      body.classList.remove("invoice-screenshot-mode", "invoice-screenshot-clean");
      body.removeAttribute("data-screenshot-scale");
      sheet.style.width = "";
      sheet.style.left = "";
      sheet.style.transform = "";
      toast.hidden = true;
      clearTimeout(cleanTimer);
    }

    toggle.addEventListener("click", function () {
      enter();
    });
    if (exitBtn) exitBtn.addEventListener("click", exit);
    frame.addEventListener("click", function () {
      if (body.classList.contains("invoice-screenshot-mode")) showControls("");
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && body.classList.contains("invoice-screenshot-mode")) exit();
    });
    window.addEventListener("resize", fit);
    window.addEventListener("orientationchange", function () {
      setTimeout(fit, 250);
    });
    if (window.visualViewport) window.visualViewport.addEventListener("resize", fit);
    Array.prototype.forEach.call(sheet.querySelectorAll("img"), function (img) {
      if (!img.complete) img.addEventListener("load", fit);
    });

    // ---- Save as Image ----
    var saveBtn = document.querySelector("[data-save-invoice-image]");
    if (saveBtn) {
      saveBtn.addEventListener("click", function () {
        var url = saveBtn.getAttribute("data-save-invoice-image");
        var form = document.getElementById("invoice-image-form");
        var label = saveBtn.textContent;
        saveBtn.disabled = true;
        saveBtn.textContent = "Preparing image…";
        var options = { credentials: "same-origin", headers: { Accept: "image/png" } };
        if (form) {
          options.method = "POST";
          options.body = new FormData(form);
        }
        fetch(url, options)
          .then(function (response) {
            var type = (response.headers.get("content-type") || "").toLowerCase();
            if (!response.ok || type.indexOf("image/png") === -1) {
              throw new Error("Invoice image is not available.");
            }
            var share = root.JRInvoiceShare;
            var filename =
              (share && share.filenameFromContentDisposition(response.headers.get("content-disposition"))) ||
              "invoice.png";
            return response.blob().then(function (blob) {
              return new File([blob], filename, { type: "image/png" });
            });
          })
          .then(function (file) {
            var nav = root.navigator;
            var canShare = false;
            try {
              canShare = !!(nav && nav.share && nav.canShare && nav.canShare({ files: [file] }));
            } catch (err) {
              canShare = false;
            }
            var isTouch = root.JRInvoiceShare && root.JRInvoiceShare.isAppleTouchDevice(nav);
            if (canShare && (isTouch || /Android/i.test(nav.userAgent || ""))) {
              return nav.share({ files: [file] }).catch(function (err) {
                if (err && err.name === "AbortError") return;
                downloadFile(file);
              });
            }
            downloadFile(file);
          })
          .catch(function () {
            window.alert("Could not prepare the invoice image. Try again.");
          })
          .then(function () {
            saveBtn.disabled = false;
            saveBtn.textContent = label;
          });
      });
    }
  }

  function downloadFile(file) {
    var objectUrl = URL.createObjectURL(file);
    var link = document.createElement("a");
    link.href = objectUrl;
    link.download = file.name || "invoice.png";
    link.rel = "noopener";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    setTimeout(function () {
      URL.revokeObjectURL(objectUrl);
    }, 1500);
  }

  var api = { bestFit: bestFit, LAYOUT_WIDTHS: LAYOUT_WIDTHS };
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  } else {
    root.JRInvoiceScreenshot = api;
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", init);
    } else {
      init();
    }
  }
})(typeof window !== "undefined" ? window : this);
