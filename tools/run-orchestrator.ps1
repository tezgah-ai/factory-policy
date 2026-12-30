# Orchestrator'ı sürekli çalıştırır (Zamanlanmış görev: FactoryOrchestrator). Süreç düşerse 30 saniye sonra yeniden başlar.
# Kurulum: bu dosyayı FACTORY_HOME'a kopyalayın; görev oradakini çalıştırır.
# Durdur: Stop-ScheduledTask FactoryOrchestrator   Başlat: Start-ScheduledTask FactoryOrchestrator
$env:FACTORY_HOME = "$env:USERPROFILE\.factory"
$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8   # yoksa log'da Türkçe harfler bozulur
$log = "$env:FACTORY_HOME\orchestrator.log"
Set-Location "O:\factory-policy"
while ($true) {
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 10MB) { Move-Item -Force $log "$log.1" }   # kaynak audit log'dur; bu dosya yalnızca konsol çıktısıdır
    "$(Get-Date -Format s) --- orchestrator başlıyor ---" | Out-File -FilePath $log -Append -Encoding utf8
    & "O:\factory-policy\.venv\Scripts\python.exe" -m orchestrator run *>&1 | Out-File -FilePath $log -Append -Encoding utf8
    "$(Get-Date -Format s) --- orchestrator durdu (çıkış $LASTEXITCODE); 30 sn sonra yeniden ---" | Out-File -FilePath $log -Append -Encoding utf8
    Start-Sleep -Seconds 30
}
