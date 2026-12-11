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
  "--add-data", "$app\relatos.py;programa",
  "--add-data", "$app\avaliacao.py;programa",
  "--add-data", "$app\aprendizado.md;programa",
  "--add-data", "$app\versao.txt;programa",
  "--add-data", "$app\web;programa\web"
)
# chave da API e token dos relatos vão dentro do .exe (arquivos que nunca vão para o GitHub)
$embutido = [ordered]@{}
$arqChave = Join-Path $PSScriptRoot "chave-api.txt"
$chave = if (Test-Path $arqChave) { "$(Get-Content $arqChave -Raw)".Trim() } else { "" }
if ($chave) {
  if ($chave -notmatch '^sk-ant-') { throw "chave-api.txt não contém uma chave válida (deve começar com sk-ant-)." }
  $embutido.api_key = $chave
  Write-Host "Chave da API incluída no instalador." -ForegroundColor Green
} else {
  Write-Host "AVISO: chave-api.txt vazio - ela vai precisar colar a chave em Configurações." -ForegroundColor Yellow
}
$arqToken = Join-Path $PSScriptRoot "token-relatos.txt"
$token = if (Test-Path $arqToken) { "$(Get-Content $arqToken -Raw)".Trim() } else { "" }
if ($token) {
  if ($token -notmatch '^github_pat_') { throw "token-relatos.txt deve conter um token fine-grained do GitHub (começa com github_pat_)." }
  $embutido.token_relatos = $token
  $embutido.repo_relatos = "contatosergiofontes-glitch/caderno-do-box-relatos"
  Write-Host "Relatos automáticos incluídos no instalador." -ForegroundColor Green
} else {
  Write-Host "AVISO: token-relatos.txt vazio - os relatos ficam guardados no computador dela até ter token." -ForegroundColor Yellow
}
$chaveTmp = $null
if ($embutido.Count) {
  $chaveTmp = Join-Path $build "embutido.json"
  [IO.File]::WriteAllText($chaveTmp, ($embutido | ConvertTo-Json), (New-Object Text.UTF8Encoding $false))
  $dados += @("--add-data", "$chaveTmp;.")
}

# bibliotecas que vêm junto por tabela mas o programa não usa (deixa o .exe menor)
$excluir = @()
foreach ($m in "setuptools","pkg_resources","aiohttp","click","multiprocessing","pydoc_data","pydoc","tkinter",
               "unittest","lib2to3","pip","packaging","IPython","matplotlib","numpy","boto3","botocore",
               "google","azure","websockets","test") { $excluir += @("--exclude-module", $m) }

Push-Location $build
try {
  python -m PyInstaller --noconfirm --clean --onefile --name "Caderno do Box" `
    --collect-submodules anthropic @dados @excluir "$app\iniciar.py"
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
