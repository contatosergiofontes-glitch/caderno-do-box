"""Lançador do Caderno do Box (é isto que vira o .exe).

Ao abrir:
1. Procura na internet se há versão nova do programa (versao.json publicado no GitHub).
2. Se houver, baixa o pacote (.zip com o código) para a pasta de dados e passa a usá-lo.
3. Roda a versão mais nova disponível. Se a versão baixada der erro, volta para a que veio no .exe.

Assim, atualizações do programa não exigem mandar um .exe novo - só quando mudar alguma biblioteca.
"""
# Estes imports existem para o PyInstaller incluir no .exe tudo que o programa usa
# (o código do programa é carregado de arquivo, então o PyInstaller não o enxerga sozinho).
import base64, csv, io, json, os, shutil, socket, sqlite3, sys, tempfile, threading  # noqa: E401,F401
import traceback, unicodedata, uuid, webbrowser, zipfile, difflib, re  # noqa: E401,F401
import http.server, urllib.parse, urllib.request  # noqa: E401,F401
from datetime import date, datetime  # noqa: F401
from pathlib import Path

import anthropic  # noqa: F401

URL_VERSAO_PADRAO = "https://github.com/contatosergiofontes-glitch/caderno-do-box/releases/latest/download/versao.json"

CONGELADO = getattr(sys, "frozen", False)
PASTA_EMBUTIDA = Path(sys._MEIPASS) / "programa" if CONGELADO else Path(__file__).resolve().parent
PASTA_DADOS = Path(os.environ.get(
    "CADERNO_DADOS",
    Path.home() / "Documents" / "Caderno do Box - dados" if CONGELADO else Path(__file__).resolve().parent.parent / "dados"))
PASTA_BAIXADA = PASTA_DADOS / "programa"


def versao_de(pasta: Path):
    try:
        return tuple(int(x) for x in (pasta / "versao.txt").read_text(encoding="utf-8").strip().split("."))
    except (OSError, ValueError):
        return None


def texto_versao(v):
    return ".".join(map(str, v)) if v else "?"


def url_versao():
    url = os.environ.get("CADERNO_URL_VERSAO")
    if url:
        return url
    try:
        cfg = json.loads((PASTA_DADOS / "config.json").read_text(encoding="utf-8"))
        return cfg.get("url_atualizacao") or URL_VERSAO_PADRAO
    except (OSError, json.JSONDecodeError):
        return URL_VERSAO_PADRAO


def baixar(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": "CadernoDoBox"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def procurar_atualizacao(versao_atual):
    """Baixa e instala versão nova, se houver. Nunca derruba o programa: sem internet, segue a vida."""
    try:
        info = json.loads(baixar(url_versao(), timeout=6).decode("utf-8"))
        nova = tuple(int(x) for x in str(info["versao"]).split("."))
    except Exception:  # noqa: BLE001 - sem internet, URL fora do ar, etc.
        print("  (não foi possível procurar atualização agora)")
        return
    if versao_atual and nova <= versao_atual:
        print(f"  Programa em dia (versão {texto_versao(versao_atual)}).")
        return

    print(f"  Atualização encontrada: versão {texto_versao(nova)}. Baixando...")
    try:
        url_zip = info.get("zip") or url_versao().rsplit("/", 1)[0] + "/programa.zip"
        conteudo = baixar(url_zip, timeout=60)
        with tempfile.TemporaryDirectory(dir=PASTA_DADOS) as tmp:
            destino = Path(tmp) / "novo"
            with zipfile.ZipFile(io.BytesIO(conteudo)) as z:
                for nome in z.namelist():  # proteção contra caminhos maliciosos no zip
                    alvo = (destino / nome).resolve()
                    if not str(alvo).startswith(str(destino.resolve())):
                        raise ValueError("pacote inválido")
                z.extractall(destino)
            if not (destino / "servidor.py").exists() or versao_de(destino) != nova:
                raise ValueError("pacote incompleto")
            antiga = PASTA_DADOS / "programa-anterior"
            shutil.rmtree(antiga, ignore_errors=True)
            if PASTA_BAIXADA.exists():
                PASTA_BAIXADA.rename(antiga)
            shutil.move(str(destino), str(PASTA_BAIXADA))
        print(f"  Atualizado para a versão {texto_versao(nova)}!")
        if info.get("novidades"):
            print(f"  Novidades: {info['novidades']}")
    except Exception as e:  # noqa: BLE001
        print(f"  A atualização falhou ({e}). Continuando com a versão atual.")


def escolher_pasta():
    """A versão mais nova entre a que veio no .exe e a que foi baixada."""
    v_emb, v_baix = versao_de(PASTA_EMBUTIDA), versao_de(PASTA_BAIXADA)
    if v_baix and (not v_emb or v_baix > v_emb):
        return PASTA_BAIXADA, v_baix
    return PASTA_EMBUTIDA, v_emb


def carregar_e_rodar(pasta: Path):
    sys.path.insert(0, str(pasta))
    import servidor  # noqa: E402
    servidor.VERSAO = texto_versao(versao_de(pasta))
    servidor.main()


def instalar_configuracao_embutida():
    """O .exe pode trazer a chave da API e o token dos relatos. Grava na configuração da usuária.
    A chave não sobrescreve uma chave digitada à mão; o token dos relatos sempre segue o .exe."""
    if not CONGELADO:
        return
    arq = Path(sys._MEIPASS) / "embutido.json"
    if not arq.exists():
        return
    embutido = json.loads(arq.read_text(encoding="utf-8"))
    arq_cfg = PASTA_DADOS / "config.json"
    try:
        cfg = json.loads(arq_cfg.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        cfg = {}
    novo = dict(cfg)
    chave = embutido.get("api_key")
    if chave and (not cfg.get("api_key") or cfg.get("chave_do_instalador")):
        novo["api_key"], novo["chave_do_instalador"] = chave, True
    for campo in ("token_relatos", "repo_relatos"):
        if embutido.get(campo):
            novo[campo] = embutido[campo]
    if novo != cfg:
        arq_cfg.write_text(json.dumps(novo, ensure_ascii=False, indent=2), encoding="utf-8")


def main():
    PASTA_DADOS.mkdir(parents=True, exist_ok=True)
    instalar_configuracao_embutida()
    print("Caderno do Box - verificando atualizações...")
    _, atual = escolher_pasta()
    if "--sem-atualizar" not in sys.argv:
        procurar_atualizacao(atual)
    pasta, versao = escolher_pasta()
    try:
        carregar_e_rodar(pasta)
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        if pasta == PASTA_EMBUTIDA:
            raise
        # versão baixada com defeito: volta para a que veio no .exe
        traceback.print_exc()
        print("\n  A versão baixada deu erro. Abrindo a versão original do programa...")
        for nome in ("servidor", "leitor", "relatos", "avaliacao"):
            sys.modules.pop(nome, None)
        sys.path.remove(str(pasta))
        shutil.rmtree(PASTA_BAIXADA, ignore_errors=True)
        carregar_e_rodar(PASTA_EMBUTIDA)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        input("\nDeu um erro ao abrir o programa. Tire uma foto desta tela e mande para quem instalou. "
              "Aperte Enter para fechar.")
