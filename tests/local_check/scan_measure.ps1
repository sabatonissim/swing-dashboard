# v79d (26.11.2026): how the scans did against the S&P 500 over the same 10 trading days (step 3 of the scan plan, ~16.12).
# v80z (2.12.2026): also by pattern, RS band, the S&P's trend, the stock against its own 150-day average, and by date;
# median and the 5-day result too. Results of 2.12 (scans of 3-17.11): docs/HISTORY.md section 27.3 kuf-het.
# Reads /api/backtest (one request to our server) and daily prices from Yahoo (from home, ~390 requests, ~3 minutes).
# Run: powershell -ExecutionPolicy Bypass -File tests\local_check\scan_measure.ps1
# Nothing is written anywhere; the numbers are printed.
$ErrorActionPreference='Continue'
$h=@{'User-Agent'='swing-check'}
$r=Invoke-WebRequest -UseBasicParsing -Headers $h "https://swing-dashboard-3btx.onrender.com/api/backtest?pattern=all&horizon=10"
$sig=([Text.Encoding]::UTF8.GetString($r.RawContentStream.ToArray())|ConvertFrom-Json).signals
function Get-Closes($sym){
  try { $y=Invoke-RestMethod -Headers @{'User-Agent'='Mozilla/5.0'} "https://query1.finance.yahoo.com/v8/finance/chart/$($sym)?range=1y&interval=1d" -TimeoutSec 15 } catch { return $null }
  $res=$y.chart.result[0]; $o=[ordered]@{}
  for($i=0;$i -lt $res.timestamp.Count;$i++){ $c=$res.indicators.quote[0].close[$i]; if($c -ne $null){ $o[[DateTimeOffset]::FromUnixTimeSeconds($res.timestamp[$i]).UtcDateTime.ToString('yyyy-MM-dd')]=[double]$c } }
  return $o
}
$spy=Get-Closes 'SPY'; $days=@($spy.Keys); $idx=@{}; for($i=0;$i -lt $days.Count;$i++){ $idx[$days[$i]]=$i }
$px=@{}; $n=0
foreach($t in ($sig | select -ExpandProperty ticker -Unique)){ $px[$t]=Get-Closes ($t -replace '\.','-'); $n++; Start-Sleep -Milliseconds 150 }
"tickers fetched: $n"
$rows=@()
foreach($s in $sig){
  $p=$px[$s.ticker]; if(-not $p -or -not $idx.ContainsKey($s.date)){ continue }
  $i=$idx[$s.date]; if($i+10 -ge $days.Count -or $i -lt 150){ continue }
  $d0=$days[$i]; $d5=$days[$i+5]; $d10=$days[$i+10]; $dm10=$days[$i-10]
  if(-not ($p.Contains($d0) -and $p.Contains($d10) -and $p.Contains($d5) -and $p.Contains($dm10))){ continue }
  $spyF=($spy[$d10]/$spy[$d0]-1)*100; $fwd=($p[$d10]/$p[$d0]-1)*100
  $spyF5=($spy[$d5]/$spy[$d0]-1)*100; $fwd5=($p[$d5]/$p[$d0]-1)*100
  $sma50=($days[($i-49)..$i]|%{$spy[$_]}|Measure-Object -Average).Average
  $spy10=($spy[$d0]/$spy[$dm10]-1)*100
  $win=$days[($i-62)..$i]
  $hiP=($win|?{$p.Contains($_)}|%{$p[$_]}|Measure-Object -Maximum).Maximum; $ddP=($p[$d0]/$hiP-1)*100
  $hiS=($win|%{$spy[$_]}|Measure-Object -Maximum).Maximum; $ddS=($spy[$d0]/$hiS-1)*100
  $pc=@($days[($i-149)..$i]|?{$p.Contains($_)}|%{$p[$_]}); $ma150=($pc|Measure-Object -Average).Average
  $rows+=[pscustomobject]@{date=$s.date;t=$s.ticker;pat=$s.pattern_type;rs=[int]$s.rs_rating;fwd=$fwd;rel=$fwd-$spyF;rel5=$fwd5-$spyF5;
    spyUp=($spy[$d0] -gt $sma50);spy10=$spy10;ddP=$ddP;ddgap=$ddP-$ddS;above150=($p[$d0] -gt $ma150)}
}
function Show($name,$grp){ "== $name"; $grp | sort Name | %{ $g=$_.Group; $c=$g.Count
  $med=($g|sort rel)[[int][math]::Floor(($c-1)/2)].rel
  "{0,-34} n={1,4}  avg {2,6:N2}%  med {3,6:N2}%  beat {4,5:N1}%  5d avg {5,6:N2}%  raw avg {6,6:N2}%" -f $_.Name,$c,($g|Measure-Object rel -Average).Average,$med,(($g|?{$_.rel -gt 0}).Count/$c*100),($g|Measure-Object rel5 -Average).Average,($g|Measure-Object fwd -Average).Average } }
"rows: $($rows.Count)"
Show 'all' ($rows|group {'all'})
Show 'pattern' ($rows|group pat)
Show 'RS band' ($rows|group { if($_.rs -ge 90){'a 90+'}elseif($_.rs -ge 80){'b 80-89'}elseif($_.rs -ge 70){'c 70-79'}elseif($_.rs -ge 50){'d 50-69'}else{'e <50'} })
Show 'S&P above its 50-day avg' ($rows|group { "spyUp=" + $_.spyUp })
Show 'S&P last 10 days' ($rows|group { if($_.spy10 -ge 2){'a up 2%+'}elseif($_.spy10 -ge 0){'b up 0-2%'}elseif($_.spy10 -ge -2){'c down 0-2%'}else{'d down 2%+'} })
Show 'stock above own 150-day avg' ($rows|group { "above150=" + $_.above150 })
Show 'distance from own 3-month high' ($rows|group { if($_.ddP -ge -5){'a within 5%'}elseif($_.ddP -ge -15){'b 5-15% below'}else{'c 15%+ below'} })
Show 'held up vs S&P (3-month high)' ($rows|group { if($_.ddgap -ge 0){'a better than S&P'}elseif($_.ddgap -ge -5){'b up to 5 pts worse'}else{'c 5+ pts worse'} })
Show 'date' ($rows|group date)
Show 'pattern x S&P trend' ($rows|group { $_.pat + ' | spyUp=' + $_.spyUp })
Show 'RS80+ x stock above150' ($rows|group { "rs80=" + ($_.rs -ge 80) + " above150=" + $_.above150 })

