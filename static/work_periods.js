// Booking Edit: optional second work period (when the number of movers changed mid-job).
(function () {
  var flag = document.getElementById("work_period_2_enabled");
  var box = document.getElementById("work-period-2");
  var addBtn = document.getElementById("work-period-2-add");
  var removeBtn = document.getElementById("work-period-2-remove");
  if (!flag || !box || !addBtn || !removeBtn) return;

  var startEl = document.getElementById("work_period_2_start");
  var finishEl = document.getElementById("work_period_2_finish");
  var moversEl = document.getElementById("work_period_2_movers");
  var rateEl = document.getElementById("work_period_2_rate");
  var calloutMinEl = document.getElementById("work_period_2_callout_minutes");
  var calloutFeeEl = document.getElementById("work_period_2_callout_fee");
  var calloutOverrideEl = document.getElementById("work_period_2_callout_override");
  var breakWrap = document.getElementById("extra-break-period-wrap");
  var manualRate = !!(rateEl && rateEl.value);
  var applying = false;

  // Additional call out fee = this period's hourly rate × call out minutes / 60.
  function syncCalloutFee() {
    if (!calloutFeeEl) return;
    var rate = parseFloat(rateEl ? rateEl.value : "");
    var minutes = parseInt(calloutMinEl ? calloutMinEl.value : "0", 10);
    var fee = isNaN(rate) || isNaN(minutes) || rate <= 0 || minutes <= 0
      ? 0
      : Math.round(rate * (minutes / 60) * 100) / 100;
    calloutFeeEl.value = fee.toFixed(2);
  }

  function toMinutes(value) {
    var parts = String(value || "").split(":");
    var h = parseInt(parts[0], 10);
    var m = parseInt(parts[1] || "0", 10);
    return isNaN(h) || isNaN(m) ? null : h * 60 + m;
  }

  function checkedNames(name) {
    var out = [];
    document.querySelectorAll('input[type="checkbox"][name="' + name + '"]').forEach(function (el) {
      if (el.checked) out.push(el.value);
    });
    return out;
  }

  // Same rule as work_periods.additional_person_hours (Staff Cost): Additional-only staff
  // get Period 2's hours; staff on both get only the Period 2 time outside the main span.
  window.additionalCrewPersonHours = function () {
    if (flag.value !== "1") return 0;
    var p2s = toMinutes(startEl && startEl.value);
    var p2f = toMinutes(finishEl && finishEl.value);
    if (p2s === null || p2f === null || p2f <= p2s) return 0;
    var p1sEl = document.getElementById("start_time");
    var p1fEl = document.getElementById("finish_time");
    var p1s = toMinutes(p1sEl && p1sEl.value);
    var p1f = toMinutes(p1fEl && p1fEl.value);
    var main = checkedNames("crew");
    var total = 0;
    checkedNames("work_period_2_crew").forEach(function (name) {
      if (main.indexOf(name) === -1 || p1s === null || p1f === null || p1f <= p1s) {
        total += p2f - p2s;
      } else {
        var before = Math.max(0, Math.min(p2f, p1s) - p2s);
        var after = Math.max(0, p2f - Math.max(p2s, p1f));
        total += before + after;
      }
    });
    return Math.round((total / 60) * 100) / 100;
  };

  function recalc() {
    syncCalloutFee();
    if (window.invoicePricingRecalc) window.invoicePricingRecalc();
    if (window.jobCostsRecalcStaff) window.jobCostsRecalcStaff();
  }

  function applyRate() {
    if (!moversEl || !rateEl || manualRate || !window.moverHourlyRateFor) return;
    var rate = window.moverHourlyRateFor(moversEl.value);
    if (rate === null) return;
    applying = true;
    rateEl.value = Number(rate).toFixed(2);
    applying = false;
  }

  function setOpen(open) {
    flag.value = open ? "1" : "0";
    box.hidden = !open;
    addBtn.hidden = open;
    if (breakWrap) breakWrap.hidden = !open;
    if (open) {
      var p1Finish = document.getElementById("finish_time");
      if (startEl && !startEl.value && p1Finish && p1Finish.value) startEl.value = p1Finish.value;
      if (startEl) startEl.focus();
    } else {
      [startEl, finishEl, moversEl, rateEl, calloutOverrideEl].forEach(function (el) {
        if (el) el.value = "";
      });
      if (calloutMinEl) calloutMinEl.value = "0";
      document.querySelectorAll('input[name="work_period_2_crew"]').forEach(function (el) {
        el.checked = false;
      });
      manualRate = false;
    }
    recalc();
  }

  addBtn.addEventListener("click", function () { setOpen(true); });
  removeBtn.addEventListener("click", function () { setOpen(false); });

  if (moversEl) {
    ["input", "change"].forEach(function (evt) {
      moversEl.addEventListener(evt, function () { applyRate(); recalc(); });
    });
  }
  if (rateEl) {
    rateEl.addEventListener("input", function () {
      if (!applying) manualRate = rateEl.value !== "";
      recalc();
    });
  }
  [startEl, finishEl, calloutMinEl, calloutOverrideEl].forEach(function (el) {
    if (!el) return;
    el.addEventListener("input", recalc);
    el.addEventListener("change", recalc);
  });
  document.querySelectorAll('input[name="work_period_2_crew"], input[name="crew"]').forEach(function (el) {
    el.addEventListener("change", function () {
      if (window.jobCostsRecalcStaff) window.jobCostsRecalcStaff();
    });
  });
  syncCalloutFee();
})();
