# Gera o "Caderno do Box.exe" (o motor do programa) e o .zip para mandar para ela.
# Só precisa rodar de novo se mudar alguma BIBLIOTECA (ex.: anthropic) ou o arquivo iniciar.py.
# Mudanças nas telas, na leitura ou nos cálculos vão por "Publicar atualizacao.ps1".
$ErrorActionPreference = "Stop"
$raiz = Split-Path $PSScriptRoot -Parent
$app = Join-Path $raiz "app"
$build = Join-Path $raiz "build_exe"
$saida = Join-Path $raiz "para enviar"

python -m pip install -q --upgrade pyinstaller -r (Join-Path $app "requirements.txt")
New-Item -ItemType Directory -Force $build, $saida | Out-Null

# o código do programa vai como arquivo (não como módulo) para poder ser trocado pela atualização
$dados = @(
  "--add-data", "$app\servidor.py;programa",
  "--add-data", "$app\leitor.py;programa",
  "--add-data", "$app\versao.txt;programa",
  "--add-data", "$app\web;programa\web"
)
# chave da API: se existir ferramentas\chave-api.txt, ela vai dentro do .exe e o programa já abre configurado
$arqChave = Join-Path $PSScriptRoot "chave-api.txt"
if (Test-Path $arqChave) {
  $chave = (Get-Content $arqChave -Raw).Trim()
  if ($chave -notmatch '^sk-ant-') { throw "O arquivo chave-api.txt não contém uma chave válida (deve começar com sk-ant-)." }
  $chaveTmp = Join-Path $build "chave.txt"
  [IO.File]::WriteAllText($chaveTmp, $chave, (New-Object Text.UTF8Encoding $false))
  $dados += @("--add-data", "$chaveTmp;.")
  Write-Host "Chave da API incluída no instalador." -ForegroundColor Green
} else {
  Write-Host "AVISO: sem ferramentas\chave-api.txt - ela vai precisar colar a chave em Configurações." -ForegroundColor Yellow
}

Push-Location $build
try {
  python -m PyInstaller --noconfirm --clean --onefile --name "Caderno do Box" `
    --collect-submodules anthropic @dados "$app\iniciar.py"
} finally {
  Pop-Location
  if ($chaveTmp) { Remove-Item $chaveTmp -Force -ErrorAction SilentlyContinue }
}

$exe = Join-Path $build "dist\Caderno do Box.exe"
$versao = (Get-Content (Join-Path $app "versao.txt")).Trim()
$zip = Join-Path $saida "Caderno do Box.zip"
$tmp = Join-Path $build "pacote"
Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force $tmp | Out-Null
Copy-Item $exe $tmp
Copy-Item (Join-Path $PSScriptRoot "COMO INSTALAR.txt") $tmp
Compress-Archive -Path "$tmp\*" -DestinationPath $zip -Force
Write-Host ""
Write-Host "Pronto! Mande para ela: $zip  (versao $versao)" -ForegroundColor Green
