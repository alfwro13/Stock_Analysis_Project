// Mirrors helpers.fundamentals_helpers.reverse_dcf_value for live slider recomputes.
(function () {
    'use strict';
    var YEARS = 10, GROWTH_MIN = -0.5, GROWTH_MAX = 1.5, MIN_SPREAD = 0.01;

    var box = document.getElementById('dcf-sandbox');
    if (!box) return;
    var marketCap = parseFloat(box.dataset.marketCap);
    var fcfBase = parseFloat(box.dataset.fcfBase);
    var baseDiscount = parseFloat(box.dataset.discountRate);
    var baseTerminal = parseFloat(box.dataset.terminalGrowth);
    var discountSlider = document.getElementById('dcf-discount-slider');
    var terminalSlider = document.getElementById('dcf-terminal-slider');
    var discountLabel = document.getElementById('dcf-discount-value');
    var terminalLabel = document.getElementById('dcf-terminal-value');
    var result = document.getElementById('dcf-sandbox-result');

    function value(growth, ke, gt) {
        var pv = 0, flow = fcfBase;
        for (var t = 1; t <= YEARS; t++) {
            flow = fcfBase * Math.pow(1 + growth, t);
            pv += flow / Math.pow(1 + ke, t - 0.5);
        }
        return pv + flow * (1 + gt) / (ke - gt) / Math.pow(1 + ke, YEARS);
    }

    function solve(ke, gt) {
        if (!(marketCap > 0) || !(fcfBase > 0)) return null;
        var lo = GROWTH_MIN, hi = GROWTH_MAX;
        if (value(lo, ke, gt) > marketCap || value(hi, ke, gt) < marketCap) return null;
        for (var i = 0; i < 80; i++) {
            var mid = (lo + hi) / 2;
            if (value(mid, ke, gt) < marketCap) lo = mid; else hi = mid;
        }
        return (lo + hi) / 2;
    }

    function pct(x) { return (x * 100).toFixed(2) + '%'; }

    function update() {
        var ke = parseFloat(discountSlider.value) / 100;
        var gt = parseFloat(terminalSlider.value) / 100;
        discountLabel.textContent = pct(ke);
        terminalLabel.textContent = pct(gt);
        if (gt >= ke - MIN_SPREAD) {
            result.textContent = 'Terminal growth must be at least 1 pp below the discount rate.';
            return;
        }
        var growth = solve(ke, gt);
        result.textContent = growth === null ? 'No solution in the supported growth range.' : pct(growth);
    }

    function reset() {
        discountSlider.value = (Math.round(baseDiscount * 400) / 4).toString();
        terminalSlider.value = (Math.round(baseTerminal * 400) / 4).toString();
        update();
    }

    discountSlider.addEventListener('input', update);
    terminalSlider.addEventListener('input', update);
    document.getElementById('dcf-sandbox-reset').addEventListener('click', reset);
    reset();
})();
