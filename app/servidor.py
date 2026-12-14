"""Caderno Digital do Box - servidor local.

Roda no computador e abre no navegador (também pelo celular, no mesmo Wi-Fi).
Só usa a biblioteca padrão do Python + o pacote `anthropic`.
"""
import csv
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
import webbrowser
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from avaliacao import TrocaDeModelo
from relatos import Relatos, comparar

VERSAO = "dev"  # o lançador (iniciar.py) preenche com a versão em uso
PASTA_APP = Path(__file__).resolve().parent
if getattr(sys, "frozen", False):
    _dados_padrao = Path.home() / "Documents" / "Caderno do Box - dados"  # versão .exe
else:
    _dados_padrao = PASTA_APP.parent / "dados"
PASTA_DADOS = Path(os.environ.get("CADERNO_DADOS", _dados_padrao))
PASTA_FOTOS = PASTA_DADOS / "fotos"
ARQ_BANCO = PASTA_DADOS / "caderno.db"
ARQ_CONFIG = PASTA_DADOS / "config.json"
PORTA = int(os.environ.get("CADERNO_PORTA", "8765"))

PAGAMENTOS = {"dinheiro", "pix", "cartao_credito", "cartao_debito", "cartao", "nao_informado"}
TIPOS_IMAGEM = {"image/jpeg", "image/png", "image/webp", "image/gif"}

_trava_banco = threading.Lock()


# ---------------------------------------------------------------- dados

def conectar():
    con = sqlite3.connect(ARQ_BANCO)
    con.row_factory = sqlite3.Row
    return con


def preparar_banco():
    PASTA_FOTOS.mkdir(parents=True, exist_ok=True)
    with conectar() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS paginas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                foto TEXT,
                titulo TEXT,
                observacoes TEXT,
                criado_em TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS lancamentos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pagina_id INTEGER REFERENCES paginas(id),
                data TEXT NOT NULL,
                tipo TEXT NOT NULL CHECK (tipo IN ('venda','compra')),
                descricao TEXT NOT NULL,
                quantidade REAL NOT NULL DEFAULT 1,
                valor_unitario REAL NOT NULL DEFAULT 0,
                valor_total REAL NOT NULL DEFAULT 0,
                pagamento TEXT NOT NULL DEFAULT 'nao_informado',
                texto_original TEXT DEFAULT '',
                duvida TEXT DEFAULT '',
                criado_em TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_lanc_data ON lancamentos(data);
            CREATE TABLE IF NOT EXISTS aprendizado (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tipo TEXT NOT NULL,              -- corrigido | confirmado | nao_e_item | titulo
                texto_original TEXT NOT NULL,
                dados TEXT NOT NULL,             -- JSON com lido/certo/duvida
                criado_em TEXT NOT NULL
            );
            """
        )
        # colunas novas em bancos de versões anteriores
        for tabela, coluna, tipo in (("paginas", "leitura_ia", "TEXT"), ("paginas", "modelo", "TEXT"),
                                     ("aprendizado", "pagina_id", "INTEGER")):
            existentes = {r[1] for r in con.execute(f"PRAGMA table_info({tabela})")}
            if coluna not in existentes:
                con.execute(f"ALTER TABLE {tabela} ADD COLUMN {coluna} {tipo}")


def ler_config():
    if ARQ_CONFIG.exists():
        try:
            return json.loads(ARQ_CONFIG.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return {}
    return {}


def salvar_config(cfg):
    PASTA_DADOS.mkdir(parents=True, exist_ok=True)
    ARQ_CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


RELATOS = Relatos(PASTA_DADOS, PASTA_FOTOS, lambda: ler_config(), lambda: VERSAO)


def _ler_foto(*args, **kw):
    from leitor import ler_foto
    return ler_foto(*args, **kw)


TROCA = TrocaDeModelo(conectar, lambda: ler_config(), lambda c: salvar_config(c), lambda: chave_api(),
                      _ler_foto, lambda pid: exemplos_aprendidos(pid), PASTA_FOTOS, RELATOS)


def chave_api():
    return os.environ.get("ANTHROPIC_API_KEY") or ler_config().get("api_key", "")


def numero(v, padrao=0.0):
    try:
        if isinstance(v, str):
            v = v.replace("R$", "").replace(" ", "")
            if "," in v:
                v = v.replace(".", "").replace(",", ".")
        n = float(v)
        return n if n == n else padrao  # descarta NaN
    except (TypeError, ValueError):
        return padrao


def data_valida(s):
    try:
        return datetime.strptime(str(s), "%Y-%m-%d").date().isoformat()
    except ValueError:
        return None


def limpar_item(item, data_padrao):
    tipo = item.get("tipo")
    if tipo not in ("venda", "compra"):
        raise ValueError("Cada lançamento precisa ser 'venda' ou 'compra'.")
    descricao = str(item.get("descricao", "")).strip()
    if not descricao:
        raise ValueError("Há um lançamento sem descrição.")
    qtd = numero(item.get("quantidade"), 1.0) or 1.0
    unit = numero(item.get("valor_unitario"))
    total = numero(item.get("valor_total"))
    if not total and unit:
        total = round(qtd * unit, 2)
    if not unit and total:
        unit = round(total / qtd, 2)
    pagamento = item.get("pagamento") if item.get("pagamento") in PAGAMENTOS else "nao_informado"
    return {
        "data": data_valida(item.get("data")) or data_padrao,
        "tipo": tipo,
        "descricao": descricao[:200],
        "quantidade": qtd,
        "valor_unitario": round(unit, 2),
        "valor_total": round(total, 2),
        "pagamento": pagamento,
        "texto_original": str(item.get("texto_original", ""))[:300],
        "duvida": str(item.get("duvida", ""))[:300],
    }


def chave_produto(nome):
    sem_acento = unicodedata.normalize("NFKD", str(nome)).encode("ascii", "ignore").decode()
    return " ".join(sem_acento.lower().split())


MAX_EXEMPLOS = 80


def guardar_aprendizado(con, corpo, itens_finais_brutos, pagina_id=None):
    """Transforma as correções desta página em exemplos para as próximas leituras."""
    leitura = corpo.get("leitura_ia") or {}
    itens_ia = leitura.get("itens") or []
    if not itens_ia:
        return
    comp = comparar(itens_ia, itens_finais_brutos)
    agora = datetime.now().isoformat(timespec="seconds")
    linhas = []
    for d in comp["diferencas"]:
        if d["texto_original"]:
            linhas.append(("corrigido", d["texto_original"], {"lido": d["ia"], "certo": d["corrigido"]}))
    for d in comp["duvidas_confirmadas"]:
        if d["texto_original"]:
            linhas.append(("confirmado", d["texto_original"], {"certo": d["certo"], "duvida": d["duvida"]}))
    for r in comp["removidos"]:
        if r.get("texto_original"):
            linhas.append(("nao_e_item", r["texto_original"], {"lido": r}))
    titulo = str(corpo.get("titulo", "")).strip()
    tipos = [i.get("tipo") for i in itens_finais_brutos]
    if titulo and tipos:
        predominante = max(set(tipos), key=tipos.count)
        tipos_ia = [i.get("tipo") for i in itens_ia]
        if predominante != max(set(tipos_ia), key=tipos_ia.count):  # só se a IA tinha errado o tipo
            linhas.append(("titulo", titulo, {"certo": {"tipo": predominante}}))
    for tipo, texto, dados in linhas:
        con.execute("INSERT INTO aprendizado (tipo, texto_original, dados, criado_em, pagina_id) VALUES (?,?,?,?,?)",
                    (tipo, texto, json.dumps(dados, ensure_ascii=False), agora, pagina_id))


def contar_exemplos():
    with conectar() as con:
        return con.execute("SELECT COUNT(DISTINCT tipo || '|' || texto_original) FROM aprendizado").fetchone()[0]


def exemplos_aprendidos(antes_da_pagina=None):
    """Exemplos para a leitura. Com antes_da_pagina, só o que já se sabia antes daquela página (avaliação justa).
    Se a mesma linha foi ensinada mais de uma vez, vale a mais recente."""
    with conectar() as con:
        if antes_da_pagina is None:
            linhas = con.execute("SELECT tipo, texto_original, dados FROM aprendizado ORDER BY id DESC").fetchall()
        else:
            linhas = con.execute("SELECT tipo, texto_original, dados FROM aprendizado WHERE pagina_id < ? "
                                 "ORDER BY id DESC", (antes_da_pagina,)).fetchall()
    vistos, exemplos = set(), []
    for r in linhas:
        if (r["tipo"], r["texto_original"]) in vistos:
            continue
        vistos.add((r["tipo"], r["texto_original"]))
        e = json.loads(r["dados"])
        e.update(tipo=r["tipo"], texto_original=r["texto_original"])
        exemplos.append(e)
        if len(exemplos) >= MAX_EXEMPLOS:
            break
    return list(reversed(exemplos))


def contar_repetidos(itens):
    """Quantos itens lidos já existem salvos (mesmo tipo, produto e valor) - sinal de página lida duas vezes."""
    if not itens:
        return 0
    with conectar() as con:
        existentes = {(r["tipo"], chave_produto(r["descricao"]), round(r["quantidade"], 2), round(r["valor_total"], 2))
                      for r in con.execute("SELECT tipo, descricao, quantidade, valor_total FROM lancamentos")}
    return sum((i.get("tipo"), chave_produto(i.get("descricao", "")), round(numero(i.get("quantidade"), 1), 2),
                round(numero(i.get("valor_total")), 2)) in existentes for i in itens)


def filtro_periodo(qs):
    de = data_valida((qs.get("de") or [""])[0])
    ate = data_valida((qs.get("ate") or [""])[0])
    tipo = (qs.get("tipo") or [""])[0]
    where, args = [], []
    if de:
        where.append("data >= ?"); args.append(de)
    if ate:
        where.append("data <= ?"); args.append(ate)
    if tipo in ("venda", "compra"):
        where.append("tipo = ?"); args.append(tipo)
    return (" WHERE " + " AND ".join(where)) if where else "", args


def resumo(qs):
    where, args = filtro_periodo(qs)
    with conectar() as con:
        tot = {r["tipo"]: r for r in con.execute(
            f"SELECT tipo, SUM(valor_total) total, SUM(quantidade) qtd, COUNT(*) n FROM lancamentos{where} GROUP BY tipo", args)}
        pag = con.execute(
            f"SELECT pagamento, SUM(valor_total) total, COUNT(*) n FROM lancamentos"
            f"{where + (' AND' if where else ' WHERE')} tipo='venda' GROUP BY pagamento ORDER BY total DESC", args).fetchall()
        do_periodo = con.execute(
            f"SELECT tipo, descricao, quantidade, valor_total FROM lancamentos{where}", args).fetchall()
        # custo médio usa TODAS as compras (a peça vendida hoje pode ter sido comprada meses atrás)
        compras_todas = con.execute(
            "SELECT descricao, SUM(quantidade) q, SUM(valor_total) v FROM lancamentos "
            "WHERE tipo='compra' AND valor_total > 0 GROUP BY descricao").fetchall()
        estoque_todo = con.execute(
            "SELECT descricao, SUM(CASE WHEN tipo='compra' THEN quantidade ELSE -quantidade END) q "
            "FROM lancamentos GROUP BY descricao").fetchall()
        meses = con.execute(
            f"""SELECT substr(data,1,7) mes,
                       SUM(CASE WHEN tipo='venda' THEN valor_total ELSE 0 END) vendas,
                       SUM(CASE WHEN tipo='compra' THEN valor_total ELSE 0 END) compras
                FROM lancamentos{where} GROUP BY mes ORDER BY mes""", args).fetchall()
        pendentes = con.execute(
            f"SELECT COUNT(*) FROM lancamentos{where + (' AND' if where else ' WHERE')} (duvida <> '' OR valor_total = 0)",
            args).fetchone()[0]

    # agrupa produtos pelo nome "normalizado" (sem acento, maiúscula ou espaço sobrando)
    custo = {}
    for r in compras_todas:
        c = custo.setdefault(chave_produto(r["descricao"]), [0.0, 0.0])
        c[0] += r["q"] or 0; c[1] += r["v"] or 0
    estoque = {}
    for r in estoque_todo:
        k = chave_produto(r["descricao"])
        estoque[k] = estoque.get(k, 0) + (r["q"] or 0)
    produtos = {}
    for r in do_periodo:
        k = chave_produto(r["descricao"])
        p = produtos.setdefault(k, {"descricao": r["descricao"], "qtd_vendida": 0, "total_vendido": 0,
                                    "qtd_comprada": 0, "total_gasto": 0})
        if r["tipo"] == "venda":
            p["qtd_vendida"] += r["quantidade"]; p["total_vendido"] += r["valor_total"]
        else:
            p["qtd_comprada"] += r["quantidade"]; p["total_gasto"] += r["valor_total"]
    lucro_vendas, custo_vendido, vendas_sem_custo = 0.0, 0.0, 0.0
    for k, p in produtos.items():
        q, v = custo.get(k, (0, 0))
        p["custo_medio"] = round(v / q, 2) if q else None
        p["estoque"] = round(estoque.get(k, 0), 2)
        if p["qtd_vendida"]:
            if p["custo_medio"] is not None:
                c = p["custo_medio"] * p["qtd_vendida"]
                p["lucro"] = round(p["total_vendido"] - c, 2)
                custo_vendido += c; lucro_vendas += p["lucro"]
            else:
                p["lucro"] = None
                vendas_sem_custo += p["total_vendido"]
        else:
            p["lucro"] = None
        for campo in ("total_vendido", "total_gasto"):
            p[campo] = round(p[campo], 2)
    lista_produtos = sorted(produtos.values(), key=lambda p: (-p["total_vendido"], -p["total_gasto"]))

    vendas = tot["venda"]["total"] if "venda" in tot else 0
    compras = tot["compra"]["total"] if "compra" in tot else 0
    return {
        "vendas": round(vendas or 0, 2),
        "compras": round(compras or 0, 2),
        "resultado": round((vendas or 0) - (compras or 0), 2),
        "lucro_vendas": round(lucro_vendas, 2),
        "custo_vendido": round(custo_vendido, 2),
        "vendas_sem_custo": round(vendas_sem_custo, 2),
        "n_vendas": tot["venda"]["n"] if "venda" in tot else 0,
        "n_compras": tot["compra"]["n"] if "compra" in tot else 0,
        "pecas_vendidas": tot["venda"]["qtd"] if "venda" in tot else 0,
        "por_pagamento": [dict(r) for r in pag],
        "por_produto": lista_produtos,
        "por_mes": [dict(r) for r in meses],
        "pendentes": pendentes,
    }


# ---------------------------------------------------------------- servidor

class Manipulador(BaseHTTPRequestHandler):
    server_version = "CadernoBox/1.0"

    def log_message(self, fmt, *args):  # silencioso, só erros
        pass

    # respostas
    def _json(self, obj, status=200):
        corpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def _erro(self, msg, status=400):
        self._json({"erro": msg}, status)

    def _arquivo(self, caminho: Path, tipo: str):
        if not caminho.is_file():
            return self._erro("Não encontrado", 404)
        dados = caminho.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", tipo)
        self.send_header("Cache-Control", "no-store")  # depois de atualizar, o navegador pega a tela nova
        self.send_header("Content-Length", str(len(dados)))
        self.end_headers()
        self.wfile.write(dados)

    def _corpo_json(self, limite=25 * 1024 * 1024):
        tam = int(self.headers.get("Content-Length") or 0)
        if tam > limite:
            raise ValueError("Arquivo grande demais.")
        bruto = self.rfile.read(tam) if tam else b"{}"
        return json.loads(bruto.decode("utf-8") or "{}")

    # rotas
    def do_GET(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                return self._arquivo(PASTA_APP / "web" / "index.html", "text/html; charset=utf-8")
            if url.path == "/api/config":
                return self._json({"tem_chave": bool(chave_api()), "endereco_celular": endereco_rede(),
                                   "celular_liberado": celular_liberado(),
                                   "versao": VERSAO, "relatos_ativos": RELATOS.ativo(),
                                   "relatos_pendentes": RELATOS.quantos_pendentes(),
                                   "exemplos_aprendidos": contar_exemplos(),
                                   "modelo_leitura": ler_config().get("modelo") or "claude-opus-5-5"})
            if url.path == "/api/lancamentos":
                where, args = filtro_periodo(qs)
                with conectar() as con:
                    linhas = con.execute(
                        f"SELECT * FROM lancamentos{where} ORDER BY data DESC, id DESC", args).fetchall()
                return self._json([dict(r) for r in linhas])
            if url.path == "/api/resumo":
                return self._json(resumo(qs))
            if url.path == "/api/paginas":
                with conectar() as con:
                    linhas = con.execute(
                        """SELECT p.*, COUNT(l.id) n_itens, MIN(l.data) data
                           FROM paginas p LEFT JOIN lancamentos l ON l.pagina_id = p.id
                           GROUP BY p.id ORDER BY p.id DESC""").fetchall()
                return self._json([dict(r) for r in linhas])
            if url.path.startswith("/fotos/"):
                nome = Path(url.path).name
                return self._arquivo(PASTA_FOTOS / nome, "image/jpeg")
            if url.path == "/api/backup":
                return self._backup()
            if url.path == "/api/exportar.csv":
                return self._exportar(qs)
            return self._erro("Não encontrado", 404)
        except Exception as e:  # noqa: BLE001
            return self._erro(f"Erro interno: {e}", 500)

    def do_POST(self):
        url = urlparse(self.path)
        try:
            corpo = self._corpo_json()
        except (ValueError, json.JSONDecodeError) as e:
            return self._erro(f"Pedido inválido: {e}")
        try:
            if url.path == "/api/config":
                chave = str(corpo.get("api_key", "")).strip()
                if not chave.startswith("sk-ant-"):
                    return self._erro("Essa chave não parece certa. Ela começa com sk-ant-")
                cfg = ler_config(); cfg["api_key"] = chave; salvar_config(cfg)
                return self._json({"ok": True})
            if url.path == "/api/ler":
                return self._ler(corpo)
            if url.path == "/api/salvar":
                return self._salvar(corpo)
            if url.path == "/api/lancamento":
                return self._novo(corpo)
            if url.path == "/api/liberar_celular":
                ok = liberar_celular()
                return self._json({"ok": ok, "liberado": celular_liberado()})
            if url.path == "/api/descartar":
                leitura = corpo.get("leitura_ia") or {}
                RELATOS.registrar("pagina_cancelada", {
                    "motivo": "A pessoa cancelou a página na tela de conferência",
                    "repetidos_detectados": leitura.get("repetidos", 0),
                    "leitura_ia_completa": leitura.get("itens", []),
                }, Path(str(leitura.get("foto", ""))).name or None)
                return self._json({"ok": True})
            return self._erro("Não encontrado", 404)
        except ValueError as e:
            return self._erro(str(e))
        except Exception as e:  # noqa: BLE001
            return self._erro(f"Erro interno: {e}", 500)

    def do_PUT(self):
        url = urlparse(self.path)
        partes = url.path.strip("/").split("/")
        if len(partes) == 3 and partes[:2] == ["api", "lancamento"] and partes[2].isdigit():
            try:
                corpo = self._corpo_json()
                item = limpar_item(corpo, data_valida(corpo.get("data")) or date.today().isoformat())
            except (ValueError, json.JSONDecodeError) as e:
                return self._erro(str(e))
            with _trava_banco, conectar() as con:
                con.execute(
                    """UPDATE lancamentos SET data=?, tipo=?, descricao=?, quantidade=?, valor_unitario=?,
                       valor_total=?, pagamento=?, duvida=? WHERE id=?""",
                    (item["data"], item["tipo"], item["descricao"], item["quantidade"], item["valor_unitario"],
                     item["valor_total"], item["pagamento"], item["duvida"], int(partes[2])))
            return self._json({"ok": True})
        return self._erro("Não encontrado", 404)

    def do_DELETE(self):
        url = urlparse(self.path)
        partes = url.path.strip("/").split("/")
        if len(partes) == 3 and partes[:2] == ["api", "lancamento"] and partes[2].isdigit():
            with _trava_banco, conectar() as con:
                con.execute("DELETE FROM lancamentos WHERE id=?", (int(partes[2]),))
            return self._json({"ok": True})
        return self._erro("Não encontrado", 404)

    # ações
    def _ler(self, corpo):
        import base64
        from leitor import ErroLeitura, ler_foto

        chave = chave_api()
        if not chave:
            return self._erro("Falta configurar a chave da API (aba Configurações).")
        media = corpo.get("media_type", "image/jpeg")
        if media not in TIPOS_IMAGEM:
            return self._erro("Envie uma foto (JPG ou PNG).")
        try:
            imagem = base64.b64decode(corpo.get("imagem", ""), validate=True)
        except ValueError:
            return self._erro("A foto chegou corrompida. Tente de novo.")
        if not imagem:
            return self._erro("Nenhuma foto recebida.")

        # guarda a foto para consulta futura
        nome = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}.jpg"
        (PASTA_FOTOS / nome).write_bytes(imagem)

        try:
            with conectar() as con:
                nomes = [r[0] for r in con.execute(
                    "SELECT descricao FROM lancamentos GROUP BY descricao ORDER BY COUNT(*) DESC")]
            vistos, conhecidos = set(), []
            for n in nomes:
                if chave_produto(n) not in vistos and len(conhecidos) < 300:
                    vistos.add(chave_produto(n)); conhecidos.append(n)
            resultado = ler_foto(imagem, media, chave, date.today().year, corpo.get("dica", ""), conhecidos,
                                 exemplos_aprendidos(), ler_config().get("modelo"))
        except ErroLeitura as e:
            RELATOS.relatar_erro(str(e), nome, corpo.get("dica", ""))
            return self._erro(str(e), 502)
        resultado["dica_enviada"] = corpo.get("dica", "")
        resultado["foto"] = nome
        resultado["repetidos"] = contar_repetidos(resultado.get("itens", []))
        return self._json(resultado)

    def _salvar(self, corpo):
        data_padrao = data_valida(corpo.get("data")) or date.today().isoformat()
        itens_brutos = corpo.get("itens") or []
        if not itens_brutos:
            raise ValueError("Nenhum lançamento para salvar.")
        itens = [limpar_item(i, data_padrao) for i in itens_brutos]
        foto = Path(str(corpo.get("foto", ""))).name or None
        agora = datetime.now().isoformat(timespec="seconds")
        with _trava_banco, conectar() as con:
            leitura = corpo.get("leitura_ia") or {}
            leitura_guardada = json.dumps({"itens": leitura.get("itens", []), "titulo_pagina": leitura.get("titulo_pagina", ""),
                                           "data_pagina": leitura.get("data_pagina", "")}, ensure_ascii=False) if leitura else None
            cur = con.execute(
                "INSERT INTO paginas (foto, titulo, observacoes, criado_em, leitura_ia, modelo) VALUES (?,?,?,?,?,?)",
                (foto, str(corpo.get("titulo", ""))[:200], str(corpo.get("observacoes", ""))[:1000], agora,
                 leitura_guardada, leitura.get("modelo")))
            pagina_id = cur.lastrowid
            con.executemany(
                """INSERT INTO lancamentos (pagina_id, data, tipo, descricao, quantidade, valor_unitario,
                   valor_total, pagamento, texto_original, duvida, criado_em) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                [(pagina_id, i["data"], i["tipo"], i["descricao"], i["quantidade"], i["valor_unitario"],
                  i["valor_total"], i["pagamento"], i["texto_original"], i["duvida"], agora) for i in itens])
            try:
                guardar_aprendizado(con, corpo, [{**limpo, "_orig": bruto.get("_orig")}
                                                 for limpo, bruto in zip(itens, itens_brutos)], pagina_id)
            except Exception:  # noqa: BLE001 - aprendizado nunca pode impedir de salvar
                pass
        RELATOS.relatar_pagina(corpo, [{**limpo, "_orig": bruto.get("_orig")} for limpo, bruto in zip(itens, itens_brutos)], foto)
        TROCA.em_segundo_plano()
        return self._json({"ok": True, "salvos": len(itens), "pagina_id": pagina_id})

    def _novo(self, corpo):
        item = limpar_item(corpo, data_valida(corpo.get("data")) or date.today().isoformat())
        agora = datetime.now().isoformat(timespec="seconds")
        with _trava_banco, conectar() as con:
            con.execute(
                """INSERT INTO lancamentos (pagina_id, data, tipo, descricao, quantidade, valor_unitario,
                   valor_total, pagamento, texto_original, duvida, criado_em) VALUES (NULL,?,?,?,?,?,?,?,'',?,?)""",
                (item["data"], item["tipo"], item["descricao"], item["quantidade"], item["valor_unitario"],
                 item["valor_total"], item["pagamento"], item["duvida"], agora))
        return self._json({"ok": True})

    def _exportar(self, qs):
        where, args = filtro_periodo(qs)
        with conectar() as con:
            linhas = con.execute(f"SELECT * FROM lancamentos{where} ORDER BY data, id", args).fetchall()
        saida = io.StringIO()
        w = csv.writer(saida, delimiter=";")
        w.writerow(["Data", "Tipo", "Descrição", "Quantidade", "Valor unitário", "Valor total", "Pagamento", "Conferir"])
        br = lambda n: f"{n:.2f}".replace(".", ",")  # noqa: E731
        for r in linhas:
            w.writerow([r["data"], r["tipo"], r["descricao"], br(r["quantidade"]).replace(",00", ""),
                        br(r["valor_unitario"]), br(r["valor_total"]), r["pagamento"], r["duvida"]])
        dados = ("﻿" + saida.getvalue()).encode("utf-8")  # BOM para o Excel abrir com acentos
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", 'attachment; filename="caderno-box.csv"')
        self.send_header("Content-Length", str(len(dados)))
        self.end_headers()
        self.wfile.write(dados)


    def _backup(self):
        origem, copia = conectar(), sqlite3.connect(":memory:")
        try:
            origem.backup(copia)
            dados = copia.serialize()
        finally:
            origem.close(); copia.close()
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", f'attachment; filename="caderno-box-copia-{date.today()}.db"')
        self.send_header("Content-Length", str(len(dados)))
        self.end_headers()
        self.wfile.write(dados)


def _ips_locais():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        ips += [i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)]
    except OSError:
        pass
    return list(dict.fromkeys(i for i in ips if not i.startswith(("127.", "169.254."))))


def endereco_rede():
    """Endereço para o celular. Prefere a rede de casa (192.168.x) ao endereço de VPN (10.x)."""
    def nota(ip):
        if ip.startswith("192.168."):
            return 0
        partes = ip.split(".")
        if partes[0] == "172" and 16 <= int(partes[1]) <= 31:
            return 1
        return 2 if ip.startswith("10.") else 3
    ips = sorted(_ips_locais(), key=nota)  # sorted é estável: empate fica com a rota padrão
    return f"http://{ips[0]}:{PORTA}" if ips else ""


# ---------------- celular: liberar no Firewall do Windows
REGRA_FIREWALL = "Caderno do Box - celular"
_SEM_JANELA = 0x08000000  # CREATE_NO_WINDOW


def celular_liberado():
    if os.name != "nt":
        return True
    try:
        r = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", f"name={REGRA_FIREWALL}"],
                           capture_output=True, creationflags=_SEM_JANELA, timeout=15)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return True  # sem como saber: não incomoda


def liberar_celular():
    """Pede ao Windows (tela "Deseja permitir alterações?") para liberar a porta do programa.
    Também apaga bloqueios antigos do .exe, criados quando o aviso de rede foi cancelado."""
    if os.name != "nt":
        return True
    import ctypes
    cmds = [f'netsh advfirewall firewall delete rule name="{REGRA_FIREWALL}"']
    if getattr(sys, "frozen", False):
        exe = sys.executable
        cmds += [f'netsh advfirewall firewall delete rule name=all dir=in program="{exe}"',
                 f'netsh advfirewall firewall add rule name="{REGRA_FIREWALL} (programa)" dir=in action=allow '
                 f'program="{exe}" enable=yes profile=any']
    cmds.append(f'netsh advfirewall firewall add rule name="{REGRA_FIREWALL}" dir=in action=allow '
                f'protocol=TCP localport={PORTA} enable=yes profile=any')
    r = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", "/c " + " & ".join(cmds), None, 0)
    if r <= 32:  # a pessoa clicou em "Não" ou o Windows recusou
        return False
    for _ in range(40):
        if celular_liberado():
            return True
        time.sleep(0.5)
    return False


def _versao_aberta():
    """Versão do Caderno do Box que já está rodando nesta porta (None se não for ele)."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORTA}/api/config", timeout=5) as r:
            return str(json.loads(r.read().decode("utf-8")).get("versao"))
    except Exception:  # noqa: BLE001
        return None


def _fechar_versao_antiga():
    """Fecha o Caderno do Box antigo que ficou aberto (a janela preta esquecida), para a versão nova
    entrar no lugar. Só mexe em processo com o mesmo nome deste programa."""
    if os.name != "nt" or not getattr(sys, "frozen", False):
        return False
    try:
        saida = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                               creationflags=_SEM_JANELA, timeout=15).stdout
        pids = {linha.split()[-1] for linha in saida.splitlines()
                if len(linha.split()) >= 5 and linha.split()[1].endswith(f":{PORTA}")
                and linha.split()[3].upper() in ("LISTENING", "ESCUTANDO")}
        meu_nome = Path(sys.executable).name.lower()
        fechou = False
        for pid in pids:
            if pid == str(os.getpid()):
                continue
            info = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"], capture_output=True,
                                  text=True, creationflags=_SEM_JANELA, timeout=15).stdout
            if f'"{meu_nome}"' in info.lower():
                subprocess.run(["taskkill", "/PID", pid, "/T", "/F"], capture_output=True,
                               creationflags=_SEM_JANELA, timeout=15)
                fechou = True
        return fechou
    except Exception:  # noqa: BLE001
        return False


class Servidor(ThreadingHTTPServer):
    # No Windows, "reusar endereço" deixa DOIS programas abrirem a mesma porta: a versão nova abria
    # sem erro, mas o navegador continuava falando com a versão antiga esquecida aberta.
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def _abrir_servidor():
    try:
        return Servidor(("0.0.0.0", PORTA), Manipulador)
    except OSError:
        pass
    aberta = _versao_aberta()
    if aberta is not None and aberta != VERSAO and _fechar_versao_antiga():
        print(f"Fechando a versao antiga ({aberta}) que tinha ficado aberta...")
        for _ in range(20):
            time.sleep(0.5)
            try:
                return Servidor(("0.0.0.0", PORTA), Manipulador)
            except OSError:
                pass
    return None


# ---------------- atualização com o programa aberto
# O lançador (.exe) só procura versão nova quando o programa é aberto. Como ela costuma deixar
# o programa aberto, ele também procura de tempos em tempos e, quando ninguém está mexendo,
# instala e reinicia sozinho. Depois disso, a tela avisa e basta apertar F5.
URL_VERSAO_PADRAO = "https://github.com/contatosergiofontes-glitch/caderno-do-box/releases/latest/download/versao.json"
INTERVALO_ATUALIZACAO = int(os.environ.get("CADERNO_INTERVALO_ATUALIZACAO", 20 * 60))  # segundos
SOSSEGO_ANTES_DE_REINICIAR = int(os.environ.get("CADERNO_SOSSEGO", 3 * 60))  # sem salvar/ler há tanto tempo
_atividade = {"em_curso": 0, "ultima": time.time()}
_trava_atividade = threading.Lock()


def _registrando_atividade(metodo):
    def envolto(self, *a, **kw):
        with _trava_atividade:
            _atividade["em_curso"] += 1
        try:
            return metodo(self, *a, **kw)
        finally:
            with _trava_atividade:
                _atividade["em_curso"] -= 1
                _atividade["ultima"] = time.time()
    return envolto


for _m in ("do_POST", "do_PUT", "do_DELETE"):  # leituras de foto, salvamentos, correções
    setattr(Manipulador, _m, _registrando_atividade(getattr(Manipulador, _m)))


def _sossegado():
    import avaliacao
    with _trava_atividade:
        parado = _atividade["em_curso"] == 0 and time.time() - _atividade["ultima"] >= SOSSEGO_ANTES_DE_REINICIAR
    return parado and not avaliacao._trava.locked()


def _tupla(v):
    try:
        return tuple(int(x) for x in str(v).strip().split("."))
    except ValueError:
        return None


def _url_versao():
    return os.environ.get("CADERNO_URL_VERSAO") or ler_config().get("url_atualizacao") or URL_VERSAO_PADRAO


def _baixar(url, timeout):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "CadernoDoBox"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _versao_publicada():
    try:
        info = json.loads(_baixar(_url_versao(), timeout=15).decode("utf-8"))
        return _tupla(info["versao"]), info
    except Exception:  # noqa: BLE001 - sem internet etc.
        return None, None


def _instalar(nova, info):
    """Mesmo jeito do lançador: baixa o pacote e põe em PASTA_DADOS/programa (a antiga vira programa-anterior)."""
    import shutil
    import tempfile
    import zipfile
    url_zip = info.get("zip") or _url_versao().rsplit("/", 1)[0] + "/programa.zip"
    conteudo = _baixar(url_zip, timeout=120)
    baixada = PASTA_DADOS / "programa"
    with tempfile.TemporaryDirectory(dir=PASTA_DADOS) as tmp:
        destino = Path(tmp) / "novo"
        with zipfile.ZipFile(io.BytesIO(conteudo)) as z:
            for nome in z.namelist():
                if not str((destino / nome).resolve()).startswith(str(destino.resolve())):
                    raise ValueError("pacote inválido")
            z.extractall(destino)
        if not (destino / "servidor.py").exists() or _tupla((destino / "versao.txt").read_text(encoding="utf-8")) != nova:
            raise ValueError("pacote incompleto")
        antiga = PASTA_DADOS / "programa-anterior"
        shutil.rmtree(antiga, ignore_errors=True)
        if baixada.exists():
            baixada.rename(antiga)
        shutil.move(str(destino), str(baixada))


def _anotar(msg):
    """Diário curto do programa (aberturas, atualizações), para entender problemas no computador dela."""
    try:
        arq = PASTA_DADOS / "programa.log"
        if arq.exists() and arq.stat().st_size > 200_000:
            arq.replace(PASTA_DADOS / "programa.log.1")
        with open(arq, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} [{os.getpid()}] {msg}\n")
    except OSError:
        pass


_reiniciar_ao_parar = threading.Event()


def _reabrir():
    """Abre o programa de novo (o lançador escolhe a versão mais nova) e fecha este. O navegador fica como está.
    Roda no fluxo principal, depois que o servidor parou e soltou a porta."""
    args = [sys.executable] + (sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv)
    if "--sem-navegador" not in args:
        args.append("--sem-navegador")
    if "--sem-atualizar" not in args:
        args.append("--sem-atualizar")  # acabou de instalar: não precisa procurar de novo
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")  # o .exe novo não reaproveita a pasta temporária deste
    env.pop("_MEIPASS2", None)
    try:
        novo = subprocess.Popen(args, env=env, creationflags=0x00000010 if os.name == "nt" else 0)  # CREATE_NEW_CONSOLE
        _anotar(f"reiniciando: abri o processo {novo.pid} com {args[1:]}")
    except Exception as e:  # noqa: BLE001
        _anotar(f"não consegui reabrir o programa: {e!r}")
    os._exit(0)


def _vigiar_atualizacoes(servidor):
    atual = _tupla(VERSAO)
    if not atual:  # rodando sem o lançador (versão dev): não se atualiza
        return
    while True:
        time.sleep(INTERVALO_ATUALIZACAO)
        nova, info = _versao_publicada()
        if not nova or nova <= atual:
            continue
        while not _sossegado():
            time.sleep(30)
        try:
            _instalar(nova, info)
        except Exception as e:  # noqa: BLE001
            print(f"  A atualização falhou ({e}). Tento de novo mais tarde.")
            continue
        print(f"  Versão {'.'.join(map(str, nova))} instalada. Reiniciando o programa...")
        _anotar(f"versão {'.'.join(map(str, nova))} instalada com o programa aberto; reiniciando")
        _reiniciar_ao_parar.set()
        servidor.shutdown()  # o fluxo principal solta a porta e reabre
        return


def main():
    preparar_banco()
    local = f"http://localhost:{PORTA}"
    servidor = _abrir_servidor()
    _anotar(f"versão {VERSAO} aberta" if servidor else f"versão {VERSAO}: a porta {PORTA} estava ocupada, só abri o navegador")
    if servidor is None:
        # já está aberto (dois cliques de novo): só abre o navegador
        print("O Caderno do Box ja estava aberto. Abrindo o navegador...")
        webbrowser.open(local)
        return
    print("=" * 60)
    print("  Caderno Digital do Box esta funcionando!")
    print(f"  No computador:  {local}")
    rede = endereco_rede()
    if rede:
        print(f"  No celular (mesmo Wi-Fi):  {rede}")
    print("  Para fechar, feche esta janela.")
    print("=" * 60)
    RELATOS.enviar_em_segundo_plano()  # manda o que ficou pendente de outras vezes
    TROCA.em_segundo_plano()
    threading.Thread(target=_vigiar_atualizacoes, args=(servidor,), daemon=True).start()
    if "--sem-navegador" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(local)).start()
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        pass
    servidor.server_close()
    if _reiniciar_ao_parar.is_set():
        _reabrir()


if __name__ == "__main__":
    sys.path.insert(0, str(PASTA_APP))
    main()
