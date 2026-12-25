function requestBrowserNotificationPermission() {
    if (!("Notification" in window)) {
        setStatus("browser-notif-msg", "error", "Your browser does not support desktop notifications.");
        return;
    }
    Notification.requestPermission().then(permission => {
        if (permission === "granted") {
            setStatus("browser-notif-msg", "success", "Permissions granted! You will receive system alerts while the dashboard is running.");
            new Notification("Quantamental Alerts Enabled", {
                body: "You will securely receive intraday and system alerts natively here.",
                icon: "/assets/logo_small.png"
            });
        } else {
            setStatus("browser-notif-msg", "error", "Permissions denied. Check your browser settings.");
        }
    });
}

async function triggerQuantScan() {
    try {
        const job = await postJobTrigger('/api/trigger-quant-scan');
        alert(job.ok ? "Daily Quant Screener (Portfolio & Watchlist) initiated in background. Check notifications for progress updates." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to initiate Daily Quant Screener (Portfolio & Watchlist). Network or server error.");
    }
}

async function triggerEarningsScan() {
    try {
        const job = await postJobTrigger('/api/trigger-earnings-scan');
        alert(job.ok ? "Earnings Volatility Engine initiated in background. Check notifications for progress updates." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to initiate Earnings Volatility Engine. Network or server error.");
    }
}

async function triggerSentimentScan() {
    try {
        const job = await postJobTrigger('/api/trigger-sentiment-scan');
        alert(job.ok ? "NLP Market Sentiment Engine initiated in background. Check notifications for progress updates." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to initiate NLP Market Sentiment Engine. Network or server error.");
    }
}

async function triggerXrayRiskCache() {
    const btn = document.querySelector('button[onclick="triggerXrayRiskCache()"]');
    if (btn) { btn.disabled = true; btn.textContent = '⏳ Queued…'; }
    try {
        const job = await postJobTrigger('/api/xray/trigger');
        alert(job.ok ? "Portfolio X-ray Risk Cache queued in background.\nThis fetches 1-year returns from Yahoo Finance and may take 30–60 seconds.\nCheck System Notifications for completion." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to queue Portfolio X-ray Risk Cache. Network or server error.");
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '&#9654;&#65039; Run Now'; }
    }
}

async function triggerAccountValueSnapshot() {
    const btn = document.querySelector('button[onclick="triggerAccountValueSnapshot()"]');
    if (btn) { btn.disabled = true; btn.textContent = '⏳ Queued…'; }
    try {
        const job = await postJobTrigger('/api/accounts/value-snapshot/trigger');
        alert(job.ok ? "Account Value Snapshot job queued in background. Check System Notifications for completion." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to queue Account Value Snapshot job. Network or server error.");
    } finally {
        if (btn) { btn.disabled = false; btn.innerHTML = '&#9654;&#65039; Run Now'; }
    }
}

async function triggerMLBackfill() {
    const btn = document.querySelector('button[onclick="triggerMLBackfill()"]');
    btn.disabled = true;
    btn.innerText = "▶️ Initiating Backfill...";
    try {
        const job = await postJobTrigger('/api/ml/trigger-backfill');
        alert(job.ok ? "Historical Data Backfill & Sync initiated in the background. Check system notifications for progress." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to initiate Historical Data Backfill & Sync. Network or server error.");
    }
    setTimeout(() => {
        btn.disabled = false;
        btn.innerText = "▶️ Run Backfill Now";
    }, 3000);
}

async function triggerMLTraining() {
    const btn = document.querySelector('button[onclick="triggerMLTraining()"]');
    btn.disabled = true;
    btn.innerText = "▶️ Initiating Training...";
    try {
        const job = await postJobTrigger('/api/ml/trigger-training');
        alert(job.ok ? "Global Model Training (Walk-Forward) initiated in the background. Check system notifications for progress." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to initiate Global Model Training (Walk-Forward). Network or server error.");
    }
    setTimeout(() => {
        btn.disabled = false;
        btn.innerText = "▶️ Run Training Now";
    }, 3000);
}

async function triggerMLInference() {
    const btn = document.querySelector('button[onclick="triggerMLInference()"]');
    btn.disabled = true;
    btn.innerText = "▶️ Initiating Inference...";
    try {
        const job = await postJobTrigger('/api/ml/trigger-inference');
        alert(job.ok ? "Daily ML Inference initiated in the background. Check system notifications for progress." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to initiate Daily ML Inference. Network or server error.");
    }
    setTimeout(() => {
        btn.disabled = false;
        btn.innerText = "▶️ Run Inference Now";
    }, 3000);
}

async function triggerAnomalyTraining() {
    const btn = document.querySelector('button[onclick="triggerAnomalyTraining()"]');
    btn.disabled = true;
    btn.innerText = "▶️ Training Models...";
    try {
        const job = await postJobTrigger('/api/ml/trigger-anomaly-training');
        alert(job.ok ? "Isolation Forest Anomaly Detection initiated in the background. Check system notifications for progress." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to initiate Isolation Forest Anomaly Detection. Network or server error.");
    }
    setTimeout(() => {
        btn.disabled = false;
        btn.innerText = "▶️ Train Models Now";
    }, 3000);
}

async function triggerMacroInit() {
    const btn = document.querySelector('button[onclick="triggerMacroInit()"]');
    btn.disabled = true;
    btn.innerText = "⚙️ Initializing Macro Engine...";
    try {
        const job = await postJobTrigger('/api/macro/init-pipeline');
        alert(job.ok ? "Macro data initialization started in the background. It will sync the calendar and the indicators, then update the regime labels. Check system notifications for progress. The page will reload once complete to update the button state." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to start the macro data initialization. Network or server error.");
    }
    setTimeout(() => {
        btn.disabled = false;
        btn.innerText = "⚙️ Initialize Macro Data";
    }, 3000);
}

async function triggerMacroRun() {
    const btn = document.querySelector('button[onclick="triggerMacroRun()"]');
    btn.disabled = true;
    btn.innerText = "▶️ Running Macro Data Update...";
    try {
        const job = await postJobTrigger('/api/macro/run-pipeline');
        alert(job.ok ? "Macro data run started in the background. Check system notifications for progress." : (job.message || "The server did not start the job."));
    } catch (error) {
        alert("Failed to run the macro data update. Network or server error.");
    }
    setTimeout(() => {
        btn.disabled = false;
        btn.innerText = "▶️ Run Now";
    }, 3000);
}

async function saveHFToken() {
    setStatus('hf-status-msg', 'info', 'Saving…');
    try {
        const res = await stepUpFetch('/api/save-hf-token', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ HF_TOKEN: secretValue('HF_TOKEN').trim(), CLEAR_HF_TOKEN: secretClear('HF_TOKEN') }),
        });
        const data = await res.json().catch(() => ({}));
        if (res.ok) {
            markSecretSaved('HF_TOKEN');
            setStatus('hf-status-msg', 'success', 'HF Token saved.');
            return { ok: true };
        }
        const message = data.detail || 'Failed to save.';
        setStatus('hf-status-msg', 'error', message);
        return { ok: false, message };
    } catch (e) {
        setStatus('hf-status-msg', 'error', 'Network error while saving.');
        return { ok: false, message: 'network error while saving.' };
    }
}

registerSaveGroup('hf-token', 'HuggingFace API token', saveHFToken);

async function testHFToken() {
    const btn = document.querySelector('button[onclick="testHFToken()"]');
    btn.disabled = true;
    btn.innerText = '⏳ Verifying…';
    setStatus('hf-status-msg', 'info', 'Verifying token…');
    try {
        const res = await stepUpFetch('/api/test-hf-token', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ HF_TOKEN: document.getElementById('HF_TOKEN').value.trim() }),
        });
        const data = await res.json().catch(() => ({}));
        setStatus('hf-status-msg', res.ok ? 'success' : 'error',
            res.ok ? (data.message || 'Token is valid.') : (data.detail || 'Verification failed.'));
    } catch (e) {
        setStatus('hf-status-msg', 'error', 'Network error while verifying.');
    } finally {
        btn.disabled = false;
        btn.innerText = '🧪 Verify Token';
    }
}
