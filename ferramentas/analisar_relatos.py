"""Baixa os relatos enviados pelo programa da sua mãe e mostra onde a IA está errando.

Uso:  python ferramentas/analisar_relatos.py            (baixa/atualiza e gera o resumo)
      python ferramentas/analisar_relatos.py --desde 2026-12-01

Gera RESUMO-RELATOS.md na pasta relatos/ (fora do GitHub público). Dá para abrir esse arquivo
e pedir ao Claude: "leia relatos/RESUMO-RELATOS.md e melhore a leitura".
"""
import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

REPO = "contatosergiofontes-glitch/caderno-do-box-relatos"
RAIZ = Path(__file__).resolve().parent.parent
PASTA = RAIZ / "relatos"


def baixar():
    if (PASTA / ".git").exists():
        subprocess.run(["git", "-C", str(PASTA), "pull", "-q"], check=True)
    else:
        subprocess.run(["gh", "repo", "clone", REPO, str(PASTA), "--", "-q"], check=True)


def fmt(it):
    return (f"{it.get('tipo')} | {it.get('descricao')} | qtd {it.get('quantidade')} | "
            f"un {it.get('valor_unitario')} | total {it.get('valor_total')} | {it.get('pagamento')}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--desde", default="", help="AAAA-MM-DD")
    ap.add_argument("--sem-baixar", action="store_true")
    args = ap.parse_args()
    if not args.sem_baixar:
        baixar()

    relatos = []
    for arq in sorted((PASTA / "relatos").rglob("*.json")):
        r = json.loads(arq.read_text(encoding="utf-8"))
        if r.get("criado_em", "") >= args.desde:
            r["_arquivo"] = arq
            relatos.append(r)

    paginas = [r for r in relatos if r["tipo"] == "pagina_salva"]
    canceladas = [r for r in relatos if r["tipo"] == "pagina_cancelada"]
    erros = [r for r in relatos if r["tipo"] == "erro_leitura"]
    itens_ia = sum(r["resumo"]["itens_ia"] for r in paginas)
    corrigidos = sum(r["resumo"]["corrigidos"] for r in paginas)
    removidos = sum(r["resumo"]["removidos"] for r in paginas)
    adicionados = sum(r["resumo"]["adicionados"] for r in paginas)
    campos = Counter()
    for r in paginas:
        campos.update(r["resumo"]["campos_alterados"])
    acerto = 100 * (itens_ia - corrigidos - removidos) / itens_ia if itens_ia else 0

    L = ["# Resumo dos relatos do Caderno do Box", ""]
    L += [f"- Páginas salvas: **{len(paginas)}** · canceladas: **{len(canceladas)}** · erros de leitura: **{len(erros)}**",
          f"- Linhas lidas pela IA: **{itens_ia}** · acertou sem mexer: **{acerto:.0f}%**",
          f"- Corrigidas: {corrigidos} · removidas: {removidos} · faltaram (ela adicionou): {adicionados}",
          f"- Campos mais corrigidos: {', '.join(f'{c} ({n})' for c, n in campos.most_common()) or '-'}",
          f"- Versões em uso: {', '.join(sorted({r.get('versao', '?') for r in relatos})) or '-'}", ""]

    tit = [(r.get("titulo_lido"), r.get("titulo_final")) for r in paginas if r.get("titulo_lido") != r.get("titulo_final")]
    if tit:
        L += ["## Títulos corrigidos", *[f"- `{a}` → `{b}`" for a, b in tit], ""]

    L += ["## Correções linha a linha", ""]
    for r in paginas:
        if not (r["diferencas"] or r["removidos"] or r["adicionados"]):
            continue
        L.append(f"### {r['criado_em']} — foto `{r.get('foto_no_repo', '-')}`")
        for d in r["diferencas"]:
            L.append(f"- No caderno: “{d['texto_original']}” (dúvida da IA: {d['duvida_da_ia'] or 'nenhuma'})")
            L.append(f"  - IA: {fmt(d['ia'])}")
            L.append(f"  - Certo: {fmt(d['corrigido'])}")
        for it in r["removidos"]:
            L.append(f"- REMOVIDO (IA inventou ou duplicou): “{it.get('texto_original')}” → {fmt(it)}")
        for it in r["adicionados"]:
            L.append(f"- FALTOU (ela adicionou): {fmt(it)}")
        L.append("")

    if canceladas:
        L += ["## Páginas canceladas", *[f"- {r['criado_em']} — {len(r.get('leitura_ia_completa', []))} itens lidos, "
                                         f"repetidos detectados: {r.get('repetidos_detectados', 0)} — foto `{r.get('foto_no_repo', '-')}`"
                                         for r in canceladas], ""]
    if erros:
        L += ["## Erros de leitura", *[f"- {r['criado_em']}: {r['erro']}" for r in erros], ""]

    saida = PASTA / "RESUMO-RELATOS.md"
    saida.write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L[:9]))
    print(f"\nResumo completo: {saida}")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
