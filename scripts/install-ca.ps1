<#\
.SYNOPSIS
  Installs the meta-tronome transparent-HTTPS CA into the Windows machine root store.
.DESCRIPTION
  Installs ca.crt into Cert:\LocalMachine\Root (admin required). This is a
  convenience; the manual steps and per-app/container guidance are in
  docs/ca-install-and-onboarding.md. Without -Apply this is a DRY RUN.
.EXAMPLE
  .\install-ca.ps1 -CaCert C:\transparent-ca\ca.crt -Apply
#>
param(
  [string]$CaCert = "C:\transparent-ca\ca.crt",
  [switch]$Apply
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path -LiteralPath $CaCert)) {
  Write-Error "CA cert not found: $CaCert"
  exit 1
}

if (-not $Apply) {
  Write-Host "DRY RUN - would import '$CaCert' into Cert:\LocalMachine\Root (as a trusted root)."
  Write-Host "Re-run with -Apply to install. Requires an elevated (admin) PowerShell."
  exit 0
}

Import-Certificate -LiteralPath $CaCert -CertStoreLocation Cert:\LocalMachine\Root | Out-Null
Write-Host "Installed meta-tronome CA from $CaCert into LocalMachine\Root."
Write-Host "Verify: curl.exe https://<routed-host>/ ... (no cert error), or check the cert in the Root store."