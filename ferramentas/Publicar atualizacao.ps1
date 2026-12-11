# Publica uma atualização do programa. Na próxima vez que ela abrir o Caderno do Box (com internet),
# ele baixa e passa a usar a versão nova sozinho.
#
# Uso:
#   .\ferramentas\"Publicar atualizacao.ps1" -Versao 1.0.1 -Novidades "Corrigi o resumo do mês"
param(
  [Parameter(Mandatory = $true)][string]$Versao,
  [string]$Novidades = ""
)
$ErrorActionPreference = "Stop"
$Repo = "contatosergiofontes-glitch/caderno-do-box"

if ($Versao -notmatch '^\d+\.\d+\.\d+$') { throw "Use o formato 1.2.3" }
$raiz = Split-Path $PSScriptRoot -Parent
$app = Join-Path $raiz "app"
$atual = (Get-Content (Join-Path $app "versao.txt")).Trim()
if ([version]$Versao -le [version]$atual) { throw "A versão nova ($Versao) precisa ser maior que a atual ($atual)." }

# confere se o código não tem erro de sintaxe antes de mandar
python -m py_compile (Join-Path $app "servidor.py") (Join-Path $app "leitor.py") (Join-Path $app "relatos.py") (Join-Path $app "avaliacao.py")
if ($LASTEXITCODE -ne 0) { throw "O código tem erro. Corrija antes de publicar." }

Set-Content -Path (Join-Path $app "versao.txt") -Value $Versao -NoNewline -Encoding ascii

$pasta = Join-Path $raiz "build_exe\publicacao"
Remove-Item -Recurse -Force $pasta -ErrorAction SilentlyContinue
$conteudo = Join-Path $pasta "conteudo"
New-Item -ItemType Directory -Force $conteudo | Out-Null
Copy-Item (Join-Path $app "servidor.py"), (Join-Path $app "leitor.py"), (Join-Path $app "relatos.py"), (Join-Path $app "avaliacao.py"), (Join-Path $app "aprendizado.md"), (Join-Path $app "versao.txt") $conteudo
Copy-Item -Recurse (Join-Path $app "web") $conteudo
$zip = Join-Path $pasta "programa.zip"
Compress-Archive -Path "$conteudo\*" -DestinationPath $zip -Force

$info = [ordered]@{
  versao    = $Versao
  zip       = "https://github.com/$Repo/releases/download/v$Versao/programa.zip"
  novidades = $Novidades
}
$json = Join-Path $pasta "versao.json"
[IO.File]::WriteAllText($json, ($info | ConvertTo-Json), (New-Object Text.UTF8Encoding $false))

$notas = if ($Novidades) { $Novidades } else { "Versão $Versao" }
gh release create "v$Versao" $zip $json --repo $Repo --title "Versão $Versao" --notes $notas --latest
if ($LASTEXITCODE -ne 0) {
  Set-Content -Path (Join-Path $app "versao.txt") -Value $atual -NoNewline -Encoding ascii
  throw "Falhou ao publicar no GitHub. A versão local voltou para $atual."
}
Write-Host ""
Write-Host "Atualização $Versao publicada! Ela recebe na próxima vez que abrir o programa." -ForegroundColor Green
