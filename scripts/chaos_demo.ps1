param(
    [string]$BaseUrl = "http://localhost:8080",
    [int]$Requests = 20
)

$ErrorActionPreference = "Stop"

function Invoke-HealthBatch {
    param(
        [string]$Label,
        [int]$Count
    )

    $counts = @{}
    $errors = 0

    for ($i = 1; $i -le $Count; $i++) {
        try {
            $resp = Invoke-WebRequest -Uri "$BaseUrl/health" -UseBasicParsing -TimeoutSec 5
            if ($resp.StatusCode -ne 200) {
                $errors++
            } else {
                $instanceId = $resp.Headers["X-Instance-Id"]
                if (-not $instanceId) { $instanceId = "unknown" }
                if (-not $counts.ContainsKey($instanceId)) {
                    $counts[$instanceId] = 0
                }
                $counts[$instanceId]++
            }
        } catch {
            $errors++
        }
    }

    $errorRate = [math]::Round(($errors / $Count) * 100.0, 2)
    Write-Host "[$Label] Total=$Count, Errors=$errors ($errorRate%), Instances=$($counts | ConvertTo-Json -Compress)"
    return @{
        Errors = $errors
        ErrorRate = $errorRate
        Instances = $counts
    }
}

Write-Host "=== 1. Baseline load balancing check ==="
$baseline = Invoke-HealthBatch -Label "Baseline" -Count 10

try {
    Write-Host "=== 2. Stopping api-2 of current Compose project ==="
    docker compose stop api-2
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to stop api-2"
    }

    Write-Host "=== 3. Sending $Requests /health requests via Nginx while api-2 is down ==="
    $degraded = Invoke-HealthBatch -Label "Chaos (api-2 down)" -Count $Requests
}
finally {
    Write-Host "=== 4. Restoring api-2 ==="
    docker compose start api-2

    $healthy = $false
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        $psLine = docker compose ps api-2 --format "{{.Status}}"
        if ($psLine -match "healthy") {
            $healthy = $true
            break
        }
        Start-Sleep -Seconds 2
    }
    if (-not $healthy) {
        Write-Warning "api-2 did not report healthy within timeout"
    }
}

Write-Host "=== 5. Verifying load balancing recovery ==="
$recovered = Invoke-HealthBatch -Label "Recovered" -Count $Requests
if ($recovered.Errors -gt 0) {
    exit 1
}
