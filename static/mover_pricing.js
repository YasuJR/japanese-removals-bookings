(function () {
  // Standard hourly rate = day of the week of the Move date × number of movers
  // (standard_rates.py; the table comes from Settings via #standard-rates-data).
  // While the rate is on the standard ("auto"), changing the Move date or the movers
  // updates it; a typed special rate is kept until "Use standard rate" is pressed.
  // The call-out fee follows the rate (callout_pricing.js). The server applies the same
  // table on save when hourly_rate_auto = 1, so the browser's clock never decides a price.
  var DEFAULT_RATES = {
    weekday: { 1: 143, 2: 215, 3: 287 },
    saturday: { 1: 163, 2: 235, 3: 307 },
    sunday: { 1: 183, 2: 255, 3: 327 }
  };
  var DAY_LABELS = { weekday: "Weekday", saturday: "Saturday", sunday: "Sunday" };
  var CALLOUT_MINUTES = { 1: 30, 2: 30, 3: 30 };
  var manualCalloutMinutesOverride = false;
  var applying = false;
  var autoInput = null;
  var hintEl = null;

  function rates() {
    var el = document.getElementById("standard-rates-data");
    if (el) {
      try {
        var data = JSON.parse(el.textContent || "{}");
        if (data && data.weekday) return data;
      } catch (e) {
        /* fall back to the defaults */
      }
    }
    return DEFAULT_RATES;
  }

  function perthTodayIso() {
    try {
      var parts = new Intl.DateTimeFormat("en-CA", {
        timeZone: "Australia/Perth", year: "numeric", month: "2-digit", day: "2-digit"
      }).format(new Date());
      if (/^\d{4}-\d{2}-\d{2}$/.test(parts)) return parts;
    } catch (e) {
      /* old browser */
    }
    return new Date().toISOString().slice(0, 10);
  }

  // A job date is a calendar date: read its weekday in UTC so the browser's own time
  // zone can never shift it to the day before / after.
  function dayType(iso) {
    var text = /^\d{4}-\d{2}-\d{2}$/.test(iso || "") ? iso : perthTodayIso();
    var p = text.split("-");
    var weekday = new Date(Date.UTC(+p[0], +p[1] - 1, +p[2])).getUTCDay(); // Sunday = 0
    if (weekday === 6) return "saturday";
    if (weekday === 0) return "sunday";
    return "weekday";
  }

  function moversInput() {
    return document.querySelector('input[name="num_movers"]');
  }

  function moveDateInput() {
    return document.querySelector('input[name="move_date"]');
  }

  function hourlyInput() {
    return (
      document.getElementById("pricing_hourly_rate") ||
      document.getElementById("hourly_rate") ||
      document.querySelector('input[name="hourly_rate"]')
    );
  }

  function calloutMinutesInput() {
    return (
      document.getElementById("callout_minutes") ||
      document.querySelector('select[name="callout_minutes"]')
    );
  }

  function standardRate(count, iso) {
    var n = parseInt(count, 10);
    if (isNaN(n)) return null;
    var row = rates()[dayType(iso)] || {};
    var value = row[String(n)];
    return value === undefined || value === null ? null : Number(value);
  }

  function currentStandard() {
    var moversEl = moversInput();
    var dateEl = moveDateInput();
    return standardRate(moversEl ? moversEl.value : "", dateEl ? dateEl.value : "");
  }

  function isAuto() {
    return autoInput && autoInput.value === "1";
  }

  function setAuto(on) {
    if (autoInput) autoInput.value = on ? "1" : "0";
    renderHint();
  }

  function dispatchFieldEvents(el) {
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  function renderHint() {
    if (!hintEl) return;
    var moversEl = moversInput();
    var dateEl = moveDateInput();
    var std = currentStandard();
    var count = moversEl ? parseInt(moversEl.value, 10) : NaN;
    if (std === null) {
      hintEl.innerHTML = "";
      hintEl.textContent = isNaN(count)
        ? ""
        : "No standard rate for " + count + " movers — enter the hourly rate.";
      return;
    }
    var label = DAY_LABELS[dayType(dateEl ? dateEl.value : "")] + " · " +
      (count === 1 ? "1 Man" : count + " Men") + ": $" + std.toFixed(2) + "/hr";
    if (isAuto()) {
      hintEl.textContent = "Standard rate — " + label + " (follows the Move date and movers)";
      return;
    }
    hintEl.textContent = "Special rate kept. Standard: " + label + " ";
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-link standard-rate-apply";
    btn.textContent = "Use standard rate";
    btn.addEventListener("click", function () {
      setAuto(true);
      applyPricingFromMovers();
    });
    hintEl.appendChild(btn);
  }

  function applyPricingFromMovers() {
    var moversEl = moversInput();
    if (!moversEl) {
      return false;
    }
    var count = parseInt(moversEl.value, 10);
    if (isNaN(count)) {
      renderHint();
      return false;
    }
    var hourlyEl = hourlyInput();
    var minutesEl = calloutMinutesInput();
    var hourlyRate = currentStandard();
    var calloutMinutes = Object.prototype.hasOwnProperty.call(CALLOUT_MINUTES, count)
      ? CALLOUT_MINUTES[count]
      : null;

    applying = true;
    var changed = false;
    if (isAuto() && hourlyEl && hourlyRate !== null && parseFloat(hourlyEl.value) !== hourlyRate) {
      hourlyEl.value = hourlyRate.toFixed(2);
      dispatchFieldEvents(hourlyEl);
      changed = true;
    }
    if (!manualCalloutMinutesOverride && minutesEl && calloutMinutes !== null &&
        String(minutesEl.value) !== String(calloutMinutes) && minutesEl.dataset.autoMinutes === "1") {
      minutesEl.value = String(calloutMinutes);
      dispatchFieldEvents(minutesEl);
      changed = true;
    }
    applying = false;
    if (changed && window.calloutPricingSync) {
      window.calloutPricingSync();
    }
    renderHint();
    return changed;
  }

  function bind() {
    var moversEl = moversInput();
    var dateEl = moveDateInput();
    var hourlyEl = hourlyInput();
    var minutesEl = calloutMinutesInput();
    if (!moversEl || (!hourlyEl && !minutesEl)) {
      return;
    }

    if (hourlyEl) {
      var form = hourlyEl.form;
      autoInput = form ? form.querySelector('input[name="hourly_rate_auto"]') : null;
      if (!autoInput) {
        autoInput = document.createElement("input");
        autoInput.type = "hidden";
        autoInput.name = "hourly_rate_auto";
        (form || hourlyEl.parentNode).appendChild(autoInput);
      }
      var initial = hourlyEl.dataset.rateAuto;
      if (initial !== "1" && initial !== "0") {
        var std = currentStandard();
        initial = std !== null && Math.abs(parseFloat(hourlyEl.value) - std) < 0.005 ? "1" : "0";
      }
      autoInput.value = initial;
      hintEl = document.createElement("p");
      hintEl.className = "hint muted standard-rate-hint";
      var anchor = hourlyEl.closest(".pricing-row") || hourlyEl.closest("label") || hourlyEl.parentNode;
      anchor.parentNode.insertBefore(hintEl, anchor.nextSibling);

      hourlyEl.addEventListener("input", function () {
        if (applying) return;
        var stdNow = currentStandard();
        // Typing the standard itself = back on the standard; anything else = special rate.
        setAuto(stdNow !== null && Math.abs(parseFloat(hourlyEl.value) - stdNow) < 0.005);
      });
    }

    // Call-out minutes follow the movers only on a new booking (as before).
    if (minutesEl) {
      minutesEl.dataset.autoMinutes = hourlyEl && hourlyEl.id === "hourly_rate" ? "1" : "0";
      minutesEl.addEventListener("input", function () {
        if (!applying) manualCalloutMinutesOverride = true;
      });
      minutesEl.addEventListener("change", function () {
        if (!applying) manualCalloutMinutesOverride = true;
      });
    }

    moversEl.addEventListener("input", applyPricingFromMovers);
    moversEl.addEventListener("change", applyPricingFromMovers);
    if (dateEl) {
      dateEl.addEventListener("input", applyPricingFromMovers);
      dateEl.addEventListener("change", applyPricingFromMovers);
    }
    applyPricingFromMovers();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }

  window.moverPricingApply = applyPricingFromMovers;
  // Same standard table (and the same Move date) for the optional second work period.
  window.moverHourlyRateFor = function (count) {
    var dateEl = moveDateInput();
    return standardRate(count, dateEl ? dateEl.value : "");
  };
  window.standardRateDayType = dayType;
})();
