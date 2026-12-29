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
# v93 (16.12.2026): the newest scans have no 10-day result yet, so /api/backtest leaves them out. /api/stocks has them, but only the LAST
# scan of each stock (a stock scanned again later is missing from its earlier day): src='latest', read them apart, 5-day result.
$lastDay=($sig | Measure-Object date -Maximum).Maximum
$r=Invoke-WebRequest -UseBasicParsing -Headers @{'User-Agent'='swing-check'} "https://swing-dashboard-3btx.onrender.com/api/stocks?limit=300" -TimeoutSec 90
$ny=[TimeZoneInfo]::FindSystemTimeZoneById('Eastern Standard Time')
foreach($s in ([Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray()) | ConvertFrom-Json)){
  $at=[DateTimeOffset]::Parse([string]$s.timestamp,[Globalization.CultureInfo]::InvariantCulture,[Globalization.DateTimeStyles]::AssumeUniversal)
  $day=[TimeZoneInfo]::ConvertTime($at,$ny).ToString('yyyy-MM-dd')
  if($day -gt $lastDay -and $s.pattern_type){ $sig+=[pscustomobject]@{ticker=$s.ticker;date=$day;pattern_type=$s.pattern_type;rs_rating=$s.rs_rating;src='latest'} }
}
"scans: $($sig.Count), with a 10-day result until $lastDay"
$tick=@('SPY') + @($sig | Select-Object -ExpandProperty ticker -Unique)
$prices=@{}
foreach($t in $tick){
  $sym=$t -replace '\.','-'
  try { $y=Invoke-RestMethod -Headers @{'User-Agent'='Mozilla/5.0'} "https://query1.finance.yahoo.com/v8/finance/chart/$($sym)?range=1y&interval=1d" -TimeoutSec 15 } catch { Start-Sleep 1; continue }
  $res=$y.chart.result[0]; if(-not $res){ continue }
  $q=$res.indicators.quote[0]; $rows=@()
  # v93: the last day can come without its close (15.12.2026, all symbols): the market price of the same day, as price_splits.py does
  $k=$res.timestamp.Count-1; $day={ param($x) [DateTimeOffset]::FromUnixTimeSeconds($x+$res.meta.gmtoffset).UtcDateTime.Date }
  if($k -ge 0 -and $q.close[$k] -eq $null -and $q.low[$k] -and (& $day $res.timestamp[$k]) -eq (& $day $res.meta.regularMarketTime)){ $q.close[$k]=$res.meta.regularMarketPrice }
  # v115 (29.12.2026): run during the session, the last bar is not a close yet: it is left out
  $end=$res.meta.currentTradingPeriod.regular.end
  $last=$res.timestamp.Count
  if($end -and [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() -lt $end -and (& $day $res.timestamp[$last-1]) -eq (& $day $end)){ $last-- }
  for($i=0;$i -lt $last;$i++){ if($q.close[$i] -ne $null){ $rows+=,@([DateTimeOffset]::FromUnixTimeSeconds($res.timestamp[$i]).UtcDateTime.ToString('yyyy-MM-dd'),[double]$q.open[$i],[double]$q.high[$i],[double]$q.low[$i],[double]$q.close[$i]) } }
  $prices[$t]=$rows
  Start-Sleep -Milliseconds 120
}
"prices: $($prices.Count) of $($tick.Count)"
$tpl=[IO.File]::ReadAllText((Join-Path $PSScriptRoot 'scan_compare_tpl.html'))
$html=$tpl.Replace('/*SIG*/null',($sig | ConvertTo-Json -Depth 3 -Compress)).Replace('/*PRICES*/null',($prices | ConvertTo-Json -Depth 5 -Compress))
[IO.File]::WriteAllText((Join-Path $Out 'check.html'),$html,(New-Object Text.UTF8Encoding $false))
"written: $(Join-Path $Out 'check.html')"
