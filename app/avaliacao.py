"""Troca automática de modelo (Opus -> Sonnet) com base no acerto real nas páginas dela.

Regras:
- Depois de PAGINAS_AVALIAR páginas lidas pelo Opus e conferidas por ela, relê essas páginas com o
  Sonnet (usando só o aprendizado que existia antes de cada página) e compara com o que ela salvou.
- Troca para o Sonnet se ele acertar >= ACERTO_MINIMO e no máximo TOLERANCIA abaixo do Opus.
  Se não, tenta de novo depois de mais PAGINAS_AVALIAR páginas.
- Depois da troca, acompanha as próximas PAGINAS_MONITORAR páginas do Sonnet. Se o acerto cair,
  volta para o Opus e só tenta de novo bem depois.
- Se config.json tiver "modelo_fixo": true, nada é trocado automaticamente.
"""
import json
import threading
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher

OPUS = "claude-opus-5-5"
SONNET = "claude-sonnet-5-5"
PAGINAS_AVALIAR = 15
PAGINAS_MONITORAR = 10
ACERTO_MINIMO = 0.90
TOLERANCIA = 0.03
QUEDA_MAXIMA = 0.05

_trava = threading.Lock()


def _norm(t):
    t = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode()
    return " ".join(t.lower().split())


def _igual(a, b):
    try:
        return abs(float(a or 0) - float(b or 0)) < 0.01
    except (TypeError, ValueError):
        return False


def pontuar(lidos, gabarito):
    """Casa cada linha do gabarito com a linha lida mais parecida.
    Devolve (certas, linhas_do_gabarito, linhas_a_mais, lista_de_erros)."""
    livres = list(range(len(lidos)))
    certas, erros = 0, []
    for g in gabarito:
        melhor, nota = None, 0.0
        for i in livres:
            n = SequenceMatcher(None, _norm(g.get("descricao")), _norm(lidos[i].get("descricao"))).ratio()
            if n > nota:
                melhor, nota = i, n
        if melhor is None or nota < 0.6:
            erros.append(f"faltou: {g.get('descricao')}")
            continue
        livres.remove(melhor)
        li = lidos[melhor]
        problemas = [c for c in ("quantidade", "valor_total") if not _igual(li.get(c), g.get(c))]
        if li.get("tipo") != g.get("tipo"):
            problemas.append("tipo")
        if (g.get("pagamento") or "nao_informado") != (li.get("pagamento") or "nao_informado"):
            problemas.append("pagamento")
        if problemas:
            erros.append(f"{g.get('descricao')}: errou {', '.join(problemas)}")
        else:
            certas += 1
    return certas, len(gabarito), len(livres), erros


def taxa(certas, linhas, extras):
    return certas / (linhas + extras) if (linhas + extras) else 0.0


class TrocaDeModelo:
    def __init__(self, conectar, ler_config, salvar_config, chave_api, ler_foto, exemplos_ate, pasta_fotos, relatos):
        self.conectar, self.ler_config, self.salvar_config = conectar, ler_config, salvar_config
        self.chave_api, self.ler_foto, self.exemplos_ate = chave_api, ler_foto, exemplos_ate
        self.pasta_fotos, self.relatos = pasta_fotos, relatos

    def em_segundo_plano(self):
        threading.Thread(target=self.verificar, daemon=True).start()

    # páginas com leitura da IA guardada e itens finais
    def _paginas(self):
        with self.conectar() as con:
            pags = con.execute(
                "SELECT id, foto, leitura_ia, modelo FROM paginas WHERE leitura_ia IS NOT NULL ORDER BY id").fetchall()
            saida = []
            for p in pags:
                finais = [dict(r) for r in con.execute(
                    "SELECT tipo, descricao, quantidade, valor_unitario, valor_total, pagamento "
                    "FROM lancamentos WHERE pagina_id = ?", (p["id"],))]
                if finais:
                    saida.append({"id": p["id"], "foto": p["foto"], "modelo": p["modelo"] or OPUS,
                                  "leitura": json.loads(p["leitura_ia"]), "finais": finais})
        return saida

    @staticmethod
    def _acerto_real(pags):
        c = l = e = 0
        for p in pags:
            a, b, x, _ = pontuar(p["leitura"].get("itens", []), p["finais"])
            c, l, e = c + a, l + b, e + x
        return taxa(c, l, e)

    def _guardar_estado(self, cfg, estado, modelo=None):
        cfg = self.ler_config()  # relê para não apagar mudanças feitas no meio tempo
        cfg["auto_modelo"] = estado
        if modelo:
            cfg["modelo"] = modelo
        self.salvar_config(cfg)

    def verificar(self):
        if not _trava.acquire(blocking=False):
            return
        try:
            cfg = self.ler_config()
            if cfg.get("modelo_fixo") or not self.chave_api():
                return
            estado = dict(cfg.get("auto_modelo") or {})
            atual = cfg.get("modelo") or OPUS
            pags = self._paginas()
            if atual == OPUS:
                self._talvez_trocar(cfg, estado, [p for p in pags if p["modelo"] == OPUS])
            elif atual == SONNET:
                self._acompanhar(cfg, estado, pags)
        except Exception as e:  # noqa: BLE001 - nunca atrapalhar o uso
            try:
                self.relatos.registrar("avaliacao_modelo_erro", {"erro": str(e)})
            except Exception:  # noqa: BLE001
                pass
        finally:
            _trava.release()

    def _talvez_trocar(self, cfg, estado, pags_opus):
        proxima = estado.get("proxima_avaliacao_em", PAGINAS_AVALIAR)
        if len(pags_opus) < proxima:
            return
        amostra = [p for p in pags_opus[-PAGINAS_AVALIAR:] if p["foto"] and (self.pasta_fotos / p["foto"]).exists()]
        if len(amostra) < PAGINAS_AVALIAR // 2:
            return
        acerto_opus = self._acerto_real(amostra)
        c = l = e = 0
        detalhes = []
        for p in amostra:
            foto = (self.pasta_fotos / p["foto"]).read_bytes()
            res = self.ler_foto(foto, "image/jpeg", self.chave_api(), datetime.now().year, "",
                                None, self.exemplos_ate(p["id"]), SONNET)
            a, b, x, erros = pontuar(res.get("itens", []), p["finais"])
            c, l, e = c + a, l + b, e + x
            detalhes.append({"pagina": p["id"], "certas": a, "linhas": b, "extras": x, "erros": erros[:5]})
        acerto_sonnet = taxa(c, l, e)
        trocar = acerto_sonnet >= ACERTO_MINIMO and acerto_sonnet >= acerto_opus - TOLERANCIA
        registro = {"quando": datetime.now().isoformat(timespec="seconds"), "acao": "avaliou",
                    "paginas": len(amostra), "acerto_opus": round(acerto_opus, 3),
                    "acerto_sonnet": round(acerto_sonnet, 3), "trocou": trocar}
        estado.setdefault("historico", []).append(registro)
        if trocar:
            ultima = max(p["id"] for p in pags_opus)
            estado.update(linha_base_opus=acerto_opus, trocou_depois_da_pagina=ultima)
            self._guardar_estado(cfg, estado, SONNET)
        else:
            estado["proxima_avaliacao_em"] = len(pags_opus) + PAGINAS_AVALIAR
            self._guardar_estado(cfg, estado)
        self.relatos.registrar("avaliacao_modelo", {**registro, "detalhes": detalhes})

    def _acompanhar(self, cfg, estado, pags):
        inicio = estado.get("trocou_depois_da_pagina", 0)
        pags_sonnet = [p for p in pags if p["modelo"] == SONNET and p["id"] > inicio]
        ja = estado.get("acompanhou_ate_pagina", inicio)
        novas = [p for p in pags_sonnet if p["id"] > ja]
        if len(novas) < PAGINAS_MONITORAR:
            return
        acerto = self._acerto_real(novas[-PAGINAS_MONITORAR:])
        base = estado.get("linha_base_opus", ACERTO_MINIMO)
        voltar = acerto < base - QUEDA_MAXIMA or acerto < ACERTO_MINIMO - QUEDA_MAXIMA
        registro = {"quando": datetime.now().isoformat(timespec="seconds"), "acao": "acompanhou",
                    "paginas": PAGINAS_MONITORAR, "acerto_sonnet_real": round(acerto, 3),
                    "linha_base_opus": round(base, 3), "voltou_para_opus": voltar}
        estado.setdefault("historico", []).append(registro)
        estado["acompanhou_ate_pagina"] = novas[-1]["id"]
        if voltar:
            n_opus = len([p for p in pags if p["modelo"] == OPUS])
            estado["proxima_avaliacao_em"] = n_opus + 2 * PAGINAS_AVALIAR
            self._guardar_estado(cfg, estado, OPUS)
        else:
            self._guardar_estado(cfg, estado)
        self.relatos.registrar("avaliacao_modelo", registro)
