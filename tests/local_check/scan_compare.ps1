param([Parameter(Mandatory=$true)][string]$Out)
# v91b (11.12.2026): rule variants for the scanner against the S&P 500 (the owner: "a falling market = few scans that
# work, no need to force them"). Results of 11.12 (scans of 3-25.11): docs/HISTORY.md section 27.3 kuf-yud-het.
# Reads /api/backtest (one request to our server) and one year of daily prices per scanned stock from Yahoo (from home,
# ~450 requests, ~3 minutes), then writes <Out>\check.html with the data inside it. Nothing is written in the project.
# Run (Out = a temporary folder OUTSIDE the project, the owner uploads the whole folder):
#   powershell -ExecutionPolicy Bypass -File tests\local_check\scan_compare.ps1 -Out <temp folder>
#   powershell -File tests\local_check\serve.ps1 -Project <repo> -Scratch <temp folder> -Port 3001   (in the background)
#   open http://localhost:3001/check.html in the built-in browser; window.RESULT has the text.
$ErrorActionPreference='Continue'
$r=Invoke-WebRequest -UseBasicParsing -Headers @{'User-Agent'='swing-check'} "https://swing-dashboard-3btx.onrender.com/api/backtest?pattern=all&horizon=10" -TimeoutSec 90
$sigJson=[Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray())
$sig=($sigJson | ConvertFrom-Json).signals
$tick=@('SPY') + @($sig | Select-Object -ExpandProperty ticker -Unique)
$prices=@{}
foreach($t in $tick){
  $sym=$t -replace '\.','-'
  try { $y=Invoke-RestMethod -Headers @{'User-Agent'='Mozilla/5.0'} "https://query1.finance.yahoo.com/v8/finance/chart/$($sym)?range=1y&interval=1d" -TimeoutSec 15 } catch { Start-Sleep 1; continue }
  $res=$y.chart.result[0]; if(-not $res){ continue }
  $q=$res.indicators.quote[0]; $rows=@()
  for($i=0;$i -lt $res.timestamp.Count;$i++){ if($q.close[$i] -ne $null){ $rows+=,@([DateTimeOffset]::FromUnixTimeSeconds($res.timestamp[$i]).UtcDateTime.ToString('yyyy-MM-dd'),[double]$q.open[$i],[double]$q.high[$i],[double]$q.low[$i],[double]$q.close[$i]) } }
  $prices[$t]=$rows
  Start-Sleep -Milliseconds 120
}
"prices: $($prices.Count) of $($tick.Count)"
$tpl=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'scan_compare_tpl.html'))
$html=$tpl.Replace('/*SIG*/null',($sig | ConvertTo-Json -Depth 3 -Compress)).Replace('/*PRICES*/null',($prices | ConvertTo-Json -Depth 5 -Compress))
[IO.File]::WriteAllText((Join-Path $Out 'check.html'),$html,(New-Object Text.UTF8Encoding $false))
"written: $(Join-Path $Out 'check.html')"
