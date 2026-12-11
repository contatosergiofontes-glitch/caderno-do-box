"""Compara modelos (ex.: Opus x Sonnet) nas páginas REAIS que ela já leu e corrigiu.

O gabarito de cada página é o que ela salvou depois de conferir. Cada página é lida de novo por cada
modelo, com o aprendizado das OUTRAS páginas (como aconteceria no dia a dia), e o script mostra
quantas linhas cada modelo acertou e quanto custou.

ATENÇÃO: gasta créditos da API (cada página x cada modelo é uma leitura).

Uso:
  python ferramentas/analisar_relatos.py                        (baixa os relatos primeiro)
  python ferramentas/comparar_modelos.py                        (Opus x Sonnet, últimas 10 páginas)
  python ferramentas/comparar_modelos.py --paginas 20 --modelos claude-opus-5-5 claude-sonnet-5-5 claude-haiku-5-5
"""
import argparse
import json
import sys
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ / "app"))
import leitor  # noqa: E402

PASTA = RAIZ / "relatos"
PRECO = {  # US$ por milhão de tokens (entrada, saída)
    "claude-opus-5-5": (4.0, 20.0),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-fable-5-2": (8.0, 40.0),
}


def norm(t):
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode()
    return " ".join(t.lower().split())


def exemplos_de(relatos):
    ex = []
    for r in relatos:
        for d in r.get("diferencas", []):
            if d.get("texto_original"):
                ex.append({"tipo": "corrigido", "texto_original": d["texto_original"], "lido": d["ia"], "certo": d["corrigido"]})
        for d in r.get("duvidas_confirmadas", []):
            if d.get("texto_original"):
                ex.append({"tipo": "confirmado", "texto_original": d["texto_original"], "certo": d["certo"], "duvida": d["duvida"]})
        for d in r.get("removidos", []):
            if d.get("texto_original"):
                ex.append({"tipo": "nao_e_item", "texto_original": d["texto_original"], "lido": d})
    return ex[-80:]


def igual_num(a, b):
    return abs(float(a or 0) - float(b or 0)) < 0.01


def pontuar(lidos, gabarito):
    """Casa cada linha do gabarito com a linha lida mais parecida e conta acertos."""
    livres = list(range(len(lidos)))
    certas = 0
    erros = []
    for g in gabarito:
        melhor, nota = None, 0.0
        for i in livres:
            n = SequenceMatcher(None, norm(g["descricao"]), norm(lidos[i]["descricao"])).ratio()
            if n > nota:
                melhor, nota = i, n
        if melhor is None or nota < 0.6:
            erros.append(f"faltou: {g['descricao']}")
            continue
        livres.remove(melhor)
        li = lidos[melhor]
        problemas = [c for c in ("quantidade", "valor_total") if not igual_num(li.get(c), g.get(c))]
        if li.get("tipo") != g.get("tipo"):
            problemas.append("tipo")
        if (g.get("pagamento") or "nao_informado") != (li.get("pagamento") or "nao_informado"):
            problemas.append("pagamento")
        if problemas:
            erros.append(f"{g['descricao']}: errou {', '.join(problemas)}")
        else:
            certas += 1
    extras = len(livres)
    return certas, erros, extras


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--paginas", type=int, default=10)
    ap.add_argument("--modelos", nargs="+", default=["claude-opus-5-5", "claude-sonnet-5-5"])
    args = ap.parse_args()

    chave = (RAIZ / "ferramentas" / "chave-api.txt").read_text(encoding="utf-8").strip()
    relatos = []
    for arq in sorted((PASTA / "relatos").rglob("*.json")):
        r = json.loads(arq.read_text(encoding="utf-8"))
        if r.get("tipo") == "pagina_salva" and r.get("itens_salvos") and r.get("foto_no_repo"):
            relatos.append(r)
    if not relatos:
        sys.exit("Nenhuma página com gabarito ainda. Rode antes: python ferramentas/analisar_relatos.py")
    alvo = relatos[-args.paginas:]
    print(f"Comparando {len(args.modelos)} modelos em {len(alvo)} páginas "
          f"({len(alvo) * len(args.modelos)} leituras, gasta créditos)...\n")

    total = {m: {"certas": 0, "linhas": 0, "extras": 0, "custo": 0.0} for m in args.modelos}
    for r in alvo:
        foto = (PASTA / r["foto_no_repo"]).read_bytes()
        outros = [o for o in relatos if o["id"] != r["id"]]
        gabarito = r["itens_salvos"]
        print(f"Página {r['id']} ({len(gabarito)} linhas):")
        for m in args.modelos:
            try:
                res = leitor.ler_foto(foto, "image/jpeg", chave, int(r["criado_em"][:4]), r.get("dica", ""),
                                      None, exemplos_de(outros), m)
            except leitor.ErroLeitura as e:
                print(f"  {m:20} ERRO: {e}")
                continue
            certas, erros, extras = pontuar(res["itens"], gabarito)
            u = res["uso"]
            pe, ps = PRECO.get(m, (0, 0))
            custo = ((u["entrada"] + u["cache_criado"] * 1.25 + u["cache_lido"] * 0.1) * pe + u["saida"] * ps) / 1e6
            t = total[m]
            t["certas"] += certas; t["linhas"] += len(gabarito); t["extras"] += extras; t["custo"] += custo
            print(f"  {m:20} {certas}/{len(gabarito)} certas, {extras} a mais, US$ {custo:.3f}")
            for e in erros[:5]:
                print(f"      - {e}")

    print("\n=== RESULTADO ===")
    for m, t in total.items():
        if t["linhas"]:
            print(f"{m:20} acerto {100 * t['certas'] / t['linhas']:5.1f}%  · linhas a mais: {t['extras']:3} "
                  f"· custo médio por página US$ {t['custo'] / len(alvo):.3f}")
    print("\nSe o modelo mais barato acertar quase o mesmo, troque MODELO em app/leitor.py e publique uma atualização.")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
