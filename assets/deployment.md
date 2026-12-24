# Deployment Guide

How to run the dashboard as a permanent service, put it behind HTTPS and embed its pages in another dashboard. Installation is in the [README](../README.md); every option in Settings is in the [Settings Guide](settings_guide.md).

* [Running as a Background Service](#running-as-a-background-service)
* [Nginx Reverse Proxy](#nginx-reverse-proxy)
* [Embed Mode](#embed-mode)

## Running as a Background Service

Run the dashboard as a systemd service so that it starts at boot, keeps its scheduled jobs running and restarts after a crash.

### 1. Create the Socket File (recommended)

A socket unit lets systemd own the dashboard's listening port, so the port stays open while the service restarts (Settings → Restart, a git-pull restart, a crash, or `systemctl restart`). Connections made during a restart wait in the kernel queue and the new process answers them, instead of the reverse proxy getting "connection refused" and returning a 502. This keeps a claude.ai connector connected when its token refresh lands in a restart (a failed refresh leaves the connector disconnected until it is re-paired in Settings → MCP Server), and Home Assistant and browsers see a short pause instead of errors.

`sudo nano /etc/systemd/system/stock_analysis_project.socket`

```
[Unit]
Description=Quantamental Stock Analysis Dashboard listening socket (kept open across restarts)

[Socket]
ListenStream=0.0.0.0:8090
NoDelay=true

[Install]
WantedBy=sockets.target
```

`ListenStream` must match `BIND_HOST` and `PORT` in `config.json`. The socket unit is optional: without it the app binds `BIND_HOST:PORT` itself, and a restart leaves the port closed for the ~30-40 seconds the app takes to start.

### 2. Create the Service File

Open your terminal and create a new systemd service file:

`sudo nano /etc/systemd/system/stock_analysis_project.service`

### 3. Add the Configuration

Paste the following block into the file.

**Important:** Replace yourusername with your actual Linux username, and verify the paths match where you cloned the repository.
```
[Unit]
Description=Quantamental Stock Analysis Dashboard
After=network.target
# Socket activation (omit these two lines if you skip the socket file)
Requires=stock_analysis_project.socket
After=stock_analysis_project.socket

[Service]
User=yourusername
UMask=0077
WorkingDirectory=/home/yourusername/Stock_Analysis_Project

# Point explicitly to the Python executable inside your virtual environment
ExecStart=/home/yourusername/Stock_Analysis_Project/venv/bin/python main.py

Restart=always
RestartSec=2
OOMPolicy=continue
Environment="PYTHONUNBUFFERED=1"
Environment="HF_HUB_OFFLINE=1"

# Optional - uncomment only if a reverse proxy on a different machine forwards requests to the app (see below)
# Environment="FORWARDED_ALLOW_IPS=<proxy-ip>"

[Install]
WantedBy=multi-user.target
```

**`HF_HUB_OFFLINE=1`:** the FinBERT sentiment model is loaded from the local Hugging Face cache at a pinned revision, and this setting stops the app from contacting the Hub on every load. On a fresh install, download the model once with the variable unset (`HF_HUB_OFFLINE=0 venv/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download('ProsusAI/finbert', revision='<NLP_FINBERT_REVISION in constants.py>', allow_patterns=['*.json', '*.txt', 'model.safetensors'])"`), run as the service user, before starting the service. The filter fetches only the safetensors weights and tokenizer files (about 420 MB); the app refuses to load a pickle `.bin`. The model weights carry the CC BY-NC-SA 4.0 license (see Credits & Acknowledgments in the [README](../README.md)).

**`Requires=` / `After=` the socket:** the dashboard takes over the socket systemd holds (it logs "Starting Quantamental Web Server on the socket held by systemd") and the short `RestartSec=2` is enough because the socket, not the app process, holds the port. If you do not use the socket file, remove those two lines and use a longer `RestartSec` (for example 5).

**`OOMPolicy=continue`:** memory-hungry jobs (the weekly Global Model Training, the multi-ticker Tail Risk (VaR) Scans and the universe part of the nightly Quantamental Analysis Engine) run in a child process of the dashboard, so that running out of memory ends that job and not the web server. systemd's default (`stop`) stops the whole service when the kernel kills any process in it, which would undo that; `continue` only logs it. A killed web process is still restarted by `Restart=always`.

**Optional - `FORWARDED_ALLOW_IPS`:** the app only trusts the client address that a reverse proxy forwards (`X-Forwarded-For`) when the proxy connects from the same machine. Leave the line commented out if Nginx runs on the same machine as the dashboard. If the proxy runs on a different machine, uncomment it and set it to that machine's address (a comma-separated list is accepted); otherwise every visitor appears to come from the proxy, they share one login rate-limit bucket, and real client addresses never reach the logs. Never set it to `*`: any host that can reach the app could then forge its address. Changing it needs `sudo systemctl daemon-reload` and a restart of the service. If you use MCP Remote Access, Settings → MCP Server → Remote Access shows the current value and the address of the last request on the public host, the app logs a warning at startup when the value is `*` or not set, and Remote Access cannot be turned on while it is `*`.

### 4. Enable and Start the Service

Run these commands to tell Linux to reload its service list, enable the socket and the app to start on boot, and spin the app up immediately (skip the socket line if you did not create the socket file):
```
sudo systemctl daemon-reload
sudo systemctl enable --now stock_analysis_project.socket
sudo systemctl enable stock_analysis_project
sudo systemctl start stock_analysis_project
```

To confirm socket activation is in use, check that `sudo systemctl status stock_analysis_project.socket` shows `active (running)` (listening) and that the service log contains "Starting Quantamental Web Server on the socket held by systemd".

**Moving an existing install to the socket:** the running service already holds the port, so stop it first (`sudo systemctl stop stock_analysis_project`), update the service file as above, run `sudo systemctl daemon-reload`, enable the socket (`sudo systemctl enable --now stock_analysis_project.socket`), then start the service.

**Keeping the app stopped:** with the socket enabled, `systemctl stop stock_analysis_project` leaves the socket listening, and the next request starts the app again. To keep it down, run `sudo systemctl stop stock_analysis_project.socket stock_analysis_project`. If you change `PORT` or `BIND_HOST` in `config.json`, change `ListenStream` in the socket file to match, run `sudo systemctl daemon-reload` and restart the socket and the service.

### Useful service commands

Once deployed as a service, you can manage the dashboard via the Web UI Settings tab, or using standard Linux commands:

* **Check if it's running:** `sudo systemctl status stock_analysis_project`
* **Check the listening socket:** `sudo systemctl status stock_analysis_project.socket`
* **Restart after manual code updates:** `sudo systemctl restart stock_analysis_project` (connections wait while the app restarts when the socket unit is enabled)
* **Stop the app and keep it stopped:** `sudo systemctl stop stock_analysis_project.socket stock_analysis_project`
* **View live server logs:** `sudo journalctl -u stock_analysis_project -f`

## Nginx Reverse Proxy

For production deployments it is strongly recommended to place the dashboard behind an Nginx reverse proxy. This adds HTTPS termination and keeps the app's port off the network.

The app sends its own security headers (a Content-Security-Policy including `frame-ancestors`, `X-Content-Type-Options`, `Referrer-Policy`, `X-XSS-Protection`, `X-Robots-Tag`), so Nginx only needs to add HSTS. It also rejects any request whose `Host` header is not on its allow-list — before it will answer through your domain, add that domain under **Settings → Core System & Currencies → Allowed Hosts** (restart required; `localhost` is always allowed).

### 1. Basic Nginx Site Configuration

Create a new site config (e.g. `/etc/nginx/sites-available/quantamental`):

```nginx
server {
    listen 443 ssl;
    server_name your.domain.com;

    ssl_certificate     /etc/ssl/certs/your_cert.pem;
    ssl_certificate_key /etc/ssl/private/your_key.pem;

    # Force HTTPS for 2 years (only add once SSL is confirmed working).
    # Every other security header is sent by the app itself.
    add_header Strict-Transport-Security "max-age=63072000; includeSubDomains; preload" always;

    # --- Proxy to the FastAPI app ---
    location / {
        proxy_pass         http://127.0.0.1:8090;
        proxy_set_header   Host              $host;
        proxy_set_header   X-Real-IP         $remote_addr;
        proxy_set_header   X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header   X-Forwarded-Proto $scheme;
    }
}

# Redirect plain HTTP to HTTPS
server {
    listen 80;
    server_name your.domain.com;
    return 301 https://$host$request_uri;
}
```

`proxy_set_header Host $host` matters: the app checks that header against **Allowed Hosts**.

**MCP Server behind a proxy:** if the `/mcp` endpoint goes through Nginx (or any reverse proxy, including the dedicated public MCP host in [MCP Server](mcp_integration.md#reverse-proxy-virtual-host)), set its read and send timeouts to 90 seconds (`proxy_read_timeout 90s; proxy_send_timeout 90s;`). Some MCP tools, such as `find_candidates`, can take longer than 30 seconds when several calls arrive together; a proxy with a shorter timeout answers 504 (shown by the assistant as "Bad Gateway") while the app is still working. Keep it under any timeout of a tunnel or CDN in front of the proxy (about 100 seconds for Cloudflare). If the proxy runs on another machine, also set **Bind Host** to the server's LAN address and block the app's port from every client except the proxy.

Enable the site and reload Nginx:
```bash
sudo ln -s /etc/nginx/sites-available/quantamental /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl reload nginx
```

### 2. Home Assistant iframe Embedding

The `frame-ancestors` part of the app's Content-Security-Policy controls which external sites may embed the dashboard in an `<iframe>`. Without it, any website could embed your dashboard (clickjacking risk).

List every origin that needs to embed the app under **Settings → Core System & Currencies → Embed Frame Ancestors** (comma-separated, restart required) — both origins for Home Assistant if it is accessible via local IP **and** an external HTTPS domain, plus a local hostname if you use one:

```
http://192.0.2.x:8123, https://ha.domain.com, http://homeassistant.local:8123
```

The dashboard's own origin (`'self'`) is always included. Do not also add a `Content-Security-Policy` or `X-Frame-Options` header in Nginx: the browser would enforce both, and `X-Frame-Options` cannot list multiple origins.

### 3. Self-Signed Certificate (LAN only)

If the dashboard is only accessible on your local network and you do not have a public domain, you can generate a self-signed certificate:

```bash
sudo openssl req -x509 -nodes -days 3650 -newkey rsa:2048 \
  -keyout /etc/ssl/private/quantamental.key \
  -out /etc/ssl/certs/quantamental.crt \
  -subj "/CN=quantamental.local"
```

Use these paths in the `ssl_certificate` / `ssl_certificate_key` directives above. Your browser will show a warning on first visit — add a permanent exception to dismiss it.

## Embed Mode

If you want to display your Portfolio or Watchlist on an external dashboard (such as Home Assistant, MagicMirror, or Grafana), you can use the built-in **Embed Mode**.

By appending a simple URL parameter, the system will automatically hide the top navigation bar, title, timestamp, and action buttons, leaving only the ultra-compact data table and the search/filter controls. This makes it perfect for clean, edge-to-edge iframe integration.

**Embed URLs:**

* **Portfolio:** http://localhost:8090/portfolio?embed=true
* **Watchlist:** http://localhost:8090/watchlist?embed=true

*(Note: Replace localhost with your actual server IP if hosting on a network device like a Raspberry Pi or NAS).*

**Avoiding the login screen (Embed Token):** a browser normally has no session cookie when loading an embedded iframe from a different origin (e.g. Home Assistant's own domain), so a plain `?embed=true` URL redirects to the login page inside the iframe instead of showing the dashboard. To skip login for embedded pages, generate an **Embed Token** from **Settings → User Account** and append it as an `embed_token` parameter:

* **Portfolio:** http://localhost:8090/portfolio?embed=true&embed_token=\<your-embed-token\>
* **Watchlist:** http://localhost:8090/watchlist?embed=true&embed_token=\<your-embed-token\>

The embed token only bypasses login for `GET` requests to the embeddable pages (`/portfolio`, `/watchlist`, `/stock/{ticker}`) when `embed=true` is also present — it grants no access to any other page or `/api/*` endpoint, unlike the API Key used by the native Home Assistant integration, which is limited to that integration's own endpoints. Generating a new embed token immediately invalidates the old one. The token is shown only once, when it is generated — copy it then; Settings afterwards shows only that a token is set.

**Example Home Assistant Webpage Card Configuration:**
```
type: iframe
url: http://192.0.2.71:8090/portfolio?embed=true&embed_token=<your-embed-token>
aspect_ratio: 100%
```

*(Omit `&embed_token=...` if you're relying on an already-logged-in session in the same browser instead — see above.)*
