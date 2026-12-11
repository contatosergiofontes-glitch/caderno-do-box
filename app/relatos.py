"""Relatos automáticos de leitura.

Cada página salva (e cada erro de leitura) vira um relato: a foto, o que a IA leu e o que a pessoa
corrigiu. Os relatos vão para um repositório PRIVADO no GitHub, para quem mantém o programa ver onde
a IA erra e melhorar - sem a usuária precisar avisar nada.

Sem internet ou sem token configurado, os relatos ficam guardados em dados/relatos_pendentes e são
enviados depois.
"""
import base64
import json
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

CAMPOS = ("tipo", "descricao", "quantidade", "valor_unitario", "valor_total", "pagamento")

_trava_envio = threading.Lock()


def _iguais(campo, a, b):
    if campo in ("quantidade", "valor_unitario", "valor_total"):
        try:
            return abs(float(a or 0) - float(b or 0)) < 0.005
        except (TypeError, ValueError):
            return a == b
    return str(a or "").strip() == str(b or "").strip()


def comparar(itens_ia, itens_finais):
    """Compara o que a IA leu com o que foi salvo. Itens finais trazem _orig = índice do item da IA."""
    usados, diferencas, adicionados = set(), [], []
    campos_alterados = {}
    for fim in itens_finais:
        idx = fim.get("_orig")
        if not isinstance(idx, int) or not (0 <= idx < len(itens_ia)):
            adicionados.append({c: fim.get(c) for c in CAMPOS})
            continue
        usados.add(idx)
        ia = itens_ia[idx]
        mudou = [c for c in CAMPOS if not _iguais(c, ia.get(c), fim.get(c))]
        # total recalculado automaticamente por mudança de qtd/preço não conta como erro separado
        if "valor_total" in mudou and ({"quantidade", "valor_unitario"} & set(mudou)):
            mudou.remove("valor_total")
        for c in mudou:
            campos_alterados[c] = campos_alterados.get(c, 0) + 1
        if mudou:
            diferencas.append({
                "_idx": idx,
                "texto_original": ia.get("texto_original", ""),
                "duvida_da_ia": ia.get("duvida", ""),
                "campos": mudou,
                "ia": {c: ia.get(c) for c in CAMPOS},
                "corrigido": {c: fim.get(c) for c in CAMPOS},
            })
    removidos = [{**{c: itens_ia[i].get(c) for c in CAMPOS}, "texto_original": itens_ia[i].get("texto_original", "")}
                 for i in range(len(itens_ia)) if i not in usados]
    com_duvida = sum(1 for i in itens_ia if i.get("duvida"))
    corrigidos_idx = {d["_idx"] for d in diferencas}
    duvidas_confirmadas = [{"texto_original": it.get("texto_original", ""), "duvida": it.get("duvida", ""),
                            "certo": {c: it.get(c) for c in CAMPOS}}
                           for i, it in enumerate(itens_ia)
                           if it.get("duvida") and i in usados and i not in corrigidos_idx]
    for d in diferencas:
        d.pop("_idx", None)
    return {
        "resumo": {
            "itens_ia": len(itens_ia),
            "itens_salvos": len(itens_finais),
            "corrigidos": len(diferencas),
            "removidos": len(removidos),
            "adicionados": len(adicionados),
            "ia_marcou_duvida": com_duvida,
            "duvidas_aceitas_sem_mudar": len(duvidas_confirmadas),
            "campos_alterados": campos_alterados,
        },
        "diferencas": diferencas,
        "duvidas_confirmadas": duvidas_confirmadas,
        "removidos": removidos,
        "adicionados": adicionados,
    }


class Relatos:
    def __init__(self, pasta_dados: Path, pasta_fotos: Path, ler_config, versao_fn):
        self.pendentes = pasta_dados / "relatos_pendentes"
        self.pasta_fotos = pasta_fotos
        self.ler_config = ler_config
        self.versao_fn = versao_fn

    # ---------------- registrar
    def registrar(self, tipo: str, dados: dict, foto: str | None = None):
        try:
            self.pendentes.mkdir(parents=True, exist_ok=True)
            agora = datetime.now()
            ident = f"{agora:%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
            relato = {"id": ident, "tipo": tipo, "criado_em": agora.isoformat(timespec="seconds"),
                      "versao": self.versao_fn(), "foto": foto, **dados}
            (self.pendentes / f"{ident}.json").write_text(
                json.dumps(relato, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception:  # noqa: BLE001 - relato nunca pode atrapalhar o uso do programa
            return
        self.enviar_em_segundo_plano()

    def relatar_pagina(self, corpo: dict, itens_finais_brutos: list, foto: str | None):
        leitura = corpo.get("leitura_ia") or {}
        itens_ia = leitura.get("itens") or []
        if not itens_ia and not itens_finais_brutos:
            return
        comp = comparar(itens_ia, itens_finais_brutos)
        self.registrar("pagina_salva", {
            "dica": leitura.get("dica_enviada", ""),
            "titulo_lido": leitura.get("titulo_pagina", ""),
            "titulo_final": corpo.get("titulo", ""),
            "data_lida": leitura.get("data_pagina", ""),
            "data_final": corpo.get("data", ""),
            "observacoes_ia": leitura.get("observacoes", ""),
            "modelo": leitura.get("modelo", ""),
            **comp,
            "leitura_ia_completa": itens_ia,
            "itens_salvos": [{c: i.get(c) for c in CAMPOS} for i in itens_finais_brutos],
        }, foto)

    def relatar_erro(self, mensagem: str, foto: str | None, dica: str = ""):
        self.registrar("erro_leitura", {"erro": mensagem, "dica": dica}, foto)

    # ---------------- enviar
    def quantos_pendentes(self):
        return len(list(self.pendentes.glob("*.json"))) if self.pendentes.exists() else 0

    def ativo(self):
        cfg = self.ler_config()
        return bool(cfg.get("token_relatos") and cfg.get("repo_relatos"))

    def enviar_em_segundo_plano(self):
        threading.Thread(target=self.enviar_pendentes, daemon=True).start()

    def enviar_pendentes(self):
        cfg = self.ler_config()
        token, repo = cfg.get("token_relatos"), cfg.get("repo_relatos")
        if not token or not repo or not self.pendentes.exists():
            return
        if not _trava_envio.acquire(blocking=False):
            return
        try:
            for arq in sorted(self.pendentes.glob("*.json")):
                try:
                    relato = json.loads(arq.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    arq.unlink(missing_ok=True)
                    continue
                base = f"relatos/{relato['criado_em'][:7]}/{relato['id']}"
                foto = relato.get("foto")
                caminho_foto = self.pasta_fotos / foto if foto else None
                if caminho_foto and caminho_foto.exists():
                    if not self._enviar(token, repo, f"{base}.jpg", caminho_foto.read_bytes(), relato["id"]):
                        return
                    relato["foto_no_repo"] = f"{base}.jpg"
                dados = json.dumps(relato, ensure_ascii=False, indent=1).encode("utf-8")
                if not self._enviar(token, repo, f"{base}.json", dados, relato["id"]):
                    return
                arq.unlink(missing_ok=True)
        finally:
            _trava_envio.release()

    @staticmethod
    def _enviar(token, repo, caminho, conteudo: bytes, ident) -> bool:
        corpo = json.dumps({"message": f"relato {ident}",
                            "content": base64.b64encode(conteudo).decode("ascii")}).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/contents/{caminho}", data=corpo, method="PUT",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "User-Agent": "CadernoDoBox", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60):
                return True
        except urllib.error.HTTPError as e:
            return e.code == 422  # já existe: enviado numa tentativa anterior
        except Exception:  # noqa: BLE001 - sem internet: tenta de novo depois
            return False
