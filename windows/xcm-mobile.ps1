#requires -Version 5.1
param([Parameter(ValueFromRemainingArguments=$true)][string[]]$Arguments = @())
$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { throw 'Este instalador USB requiere Windows.' }
$helper = Join-Path $PSScriptRoot 'mobile_workflow.py'
if (-not (Test-Path -LiteralPath $helper -PathType Leaf)) { throw 'Falta mobile_workflow.py junto al script.' }
if (Get-Command py -ErrorAction SilentlyContinue) {
    & py -3 $helper @Arguments
} elseif (Get-Command python -ErrorAction SilentlyContinue) {
    & python $helper @Arguments
} else {
    throw 'Instala Python 3.10 o posterior y vuelve a ejecutar el comando.'
}
exit $LASTEXITCODE
