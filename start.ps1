Set-Location -Path "D:\ai-birthday-reminder"

$port = 8001
$conns = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
foreach ($c in $conns) {
    if ($c.OwningProcess -gt 0) {
        Write-Host "Stopping PID $($c.OwningProcess) on port $port..."
        Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
    } else {
        Write-Host "Port $port is held by PID 0 (Windows/Hyper-V reservation). Falling back to port 8002." -ForegroundColor Yellow
        $port = 8002
    }
}

# Kill any existing ngrok.exe process
Get-Process -Name "ngrok" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue

# Start uvicorn in a new terminal window
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location 'D:\ai-birthday-reminder'; .\.venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port $port"

# Start ngrok in a second terminal window
Start-Process powershell -ArgumentList "-NoExit", "-Command", "Set-Location 'D:\ai-birthday-reminder'; .\ngrok.exe http $port"

# Check Vertex AI auth status
Write-Host ""
Write-Host "Checking Vertex AI authentication..." -ForegroundColor Cyan
.\.venv\Scripts\python.exe -c "import os; from app.config import settings; from google import genai; p=(settings.GOOGLE_CLOUD_PROJECT or '').strip(); l=(settings.GOOGLE_CLOUD_LOCATION or 'us-central1').strip(); c=genai.Client(vertexai=True, project=p, location=l) if p else None; print('Vertex AI auth: OK' if (c and c.models.generate_content(model=(settings.GEMINI_MODEL or 'gemini-3-flash-preview'), contents='ok').text) else 'Vertex AI auth: NOT CONFIGURED')"

Write-Host ""
Write-Host "Started uvicorn and ngrok on port $port!" -ForegroundColor Green
Start-Sleep -Seconds 2
Start-Process "http://127.0.0.1:$port"

try {
    Start-Sleep -Seconds 2
    $tunnels = Invoke-RestMethod -Uri "http://127.0.0.1:4040/api/tunnels" -TimeoutSec 3
    $httpsUrl = ($tunnels.tunnels | Where-Object { $_.public_url -like "https://*" } | Select-Object -First 1).public_url
    if ($httpsUrl) {
        Write-Host "Active ngrok Forwarding URL: $httpsUrl" -ForegroundColor Cyan
    }
} catch {
    Write-Host "Copy the 'Forwarding' https://... URL from the ngrok window into .env as PUBLIC_BASE_URL=..., then restart the uvicorn window." -ForegroundColor Yellow
}
