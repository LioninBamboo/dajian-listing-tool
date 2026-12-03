# Daily Trading-vs-REST read shadow comparison across the three store instances
# (Trading sunset P1). READ-ONLY against eBay.
# Output: logs\trading_sunset_compare\<yyyyMMdd>_<instance>.json/.log + <yyyyMMdd>_summary.txt
$ErrorActionPreference = 'Continue'
$python = 'C:\Python313\python.exe'
$repo = 'C:\Users\poonx\Dajian_Listing_Tool'
$script = Join-Path $repo 'scripts\compare_read_paths.py'
$outDir = Join-Path $repo 'logs\trading_sunset_compare'
New-Item -ItemType Directory -Force $outDir | Out-Null
$day = Get-Date -Format 'yyyyMMdd'
$summary = Join-Path $outDir "${day}_summary.txt"
"Trading vs REST read compare $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')" | Set-Content -Encoding utf8 $summary
$env:PYTHONIOENCODING = 'utf-8'

foreach ($inst in 'Dajian_Listing_Tool', 'GrovePop_Listing_Tool', 'AutoParts_Listing_Tool') {
    $root = Join-Path 'C:\Users\poonx' $inst
    $json = Join-Path $outDir "${day}_${inst}.json"
    $log = Join-Path $outDir "${day}_${inst}.log"
    Push-Location $root
    & $python $script --sample 80 --ended-sample 25 --hours-back 720 --out $json *> $log
    $rc = $LASTEXITCODE
    Pop-Location
    $line = "$inst exit=$rc"
    if (Test-Path $json) {
        try {
            $r = Get-Content $json -Raw -Encoding utf8 | ConvertFrom-Json
            $a = $r.active
            $line += " | active trading=$($a.trading) rest=$($a.rest) only_trading=$($a.only_trading.Count) only_rest=$($a.only_rest.Count) sku_mismatch=$($a.sku_mismatch.Count)"
            $line += " | snapshot checked=$($r.snapshot.checked) diffs=$($r.snapshot.diff_count) known=$($r.snapshot.known_count)"
            if ($r.orders.error) { $line += " | orders ERROR $($r.orders.error)" }
            else { $line += " | orders trading=$($r.orders.trading) rest=$($r.orders.rest)" }
        } catch { $line += " | (summary parse failed: $_)" }
    } else { $line += ' | no json (see log)' }
    if ($inst -eq 'AutoParts_Listing_Tool') { $line += '  [snapshot diffs expected until P3 migration]' }
    Add-Content -Encoding utf8 $summary $line
}
