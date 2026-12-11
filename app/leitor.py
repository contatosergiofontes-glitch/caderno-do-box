"""Lê a foto de uma página do caderno e devolve os lançamentos (vendas e compras).

Usa a API do Claude (visão + saída estruturada em JSON).
"""
import base64
import json
import re
from pathlib import Path

import anthropic

# Modelo usado na leitura. Para baratear, troque aqui (ex.: "claude-sonnet-5-5") e publique uma atualização.
# Antes, rode ferramentas/comparar_modelos.py para ver se o modelo mais barato acerta o suficiente.
MODELO = "claude-opus-5-5"
MODELOS_COM_FALLBACK = {"claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"}

ARQ_NOTAS = Path(__file__).resolve().parent / "aprendizado.md"

INSTRUCOES = """Você vai ler a foto de uma página do caderno de anotações de uma senhora que tem um box de venda de artesanato.
Ela anota à mão, em português, duas coisas no mesmo caderno:
- VENDAS: o que vendeu, por quanto, e a forma de pagamento (dinheiro, Pix, cartão de crédito ou débito).
- COMPRAS / GASTOS: mercadorias ou materiais que ela comprou, a quantidade e quanto pagou.

Como ela escreve:
- "$" ou "R$" depois ou antes de um número indica valor em reais. Ex.: "15$" = R$ 15,00; "3,50$" = R$ 3,50; "(18$)" = R$ 18,00.
- Vírgula é separador decimal (7,90 = 7.90).
- Aspas de repetição ("idem"), que às vezes parecem "11", " '' " ou " ll ", significam que a palavra da linha de cima se repete. Ex.: "sino concha" na linha de cima e "  ''  Bambu" embaixo = "sino Bambu". Reescreva a descrição completa, sem as aspas.
- Normalmente a linha segue: descrição - quantidade - preço. O preço costuma ser o valor de CADA unidade. Se a linha deixar claro que é o total (ex.: "total", ou uma soma), use como total.
- Quando aparecer uma soma (ex.: "colares 11+10+10+9 = 40 - 5$"), a quantidade é o resultado da soma.
- Palavras riscadas devem ser ignoradas; use o valor que ficou valendo.
- Abreviações comuns: "gde" = grande, "pq"/"peq" = pequeno, "G"/"P"/"M" = tamanhos, "cx" = caixa, "un" = unidade, "dz" = dúzia (12).
- "din", "dinh", "D" = dinheiro; "pix" = Pix; "cart", "cartão", "C", "créd", "déb" = cartão.

Para decidir se é VENDA ou COMPRA:
- Palavras como "vendi", "venda", "vendido", ou a presença da forma de pagamento do cliente indicam venda.
- Palavras como "comprei", "compra", "paguei", "gastei", "fornecedor", "material", ou listas de mercadorias com quantidade e preço de custo indicam compra.
- Se a página tiver um título (ex.: "Vendas", "Compras", "Casa", nome de fornecedor), use-o como pista e copie-o em titulo_pagina.
- Uma lista de mercadorias com quantidades e preços, sem nenhuma forma de pagamento e sem a palavra "vendi", é mais provavelmente uma COMPRA (reposição de estoque).
- Se não der para ter certeza, escolha o mais provável e explique a dúvida no campo "duvida".

Regras para cada item:
- descricao: nome do produto, completo e legível, com a primeira letra maiúscula (corrija a grafia, ex.: "Ima" -> "Ímã", "Sapo moto" fica "Sapo moto").
- quantidade: número de unidades. Se não estiver escrito, use 1.
- valor_unitario: preço de cada unidade. Use 0 se não houver preço escrito.
- valor_total: quantidade x valor_unitario (ou o total escrito). Use 0 se não houver preço.
- pagamento: "dinheiro", "pix", "cartao_credito", "cartao_debito", "cartao" (quando não diz se é crédito ou débito) ou "nao_informado". Para compras, use "nao_informado" a menos que esteja escrito.
- texto_original: o que está escrito na linha, do jeito que você leu.
- duvida: deixe vazio "" se a leitura estiver clara. Se algum número ou palavra estiver difícil de ler, ou se não tiver preço, escreva aqui de forma curta o que precisa ser conferido (ex.: "quantidade pode ser 18 ou 10", "sem preço anotado").
- Não invente itens nem valores. Linhas totalmente ilegíveis entram com descricao "Ilegível" e a dúvida explicada.

data_pagina: se houver data escrita na página, devolva no formato AAAA-MM-DD (se faltar o ano, use o ano informado abaixo). Se não houver data, devolva "".
observacoes: qualquer coisa importante da página que não virou item (ex.: totais escritos por ela, recados). Pode ser "".
"""

ESQUEMA = {
    "type": "object",
    "properties": {
        "titulo_pagina": {"type": "string"},
        "data_pagina": {"type": "string"},
        "observacoes": {"type": "string"},
        "itens": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "tipo": {"type": "string", "enum": ["venda", "compra"]},
                    "descricao": {"type": "string"},
                    "quantidade": {"type": "number"},
                    "valor_unitario": {"type": "number"},
                    "valor_total": {"type": "number"},
                    "pagamento": {
                        "type": "string",
                        "enum": ["dinheiro", "pix", "cartao_credito", "cartao_debito", "cartao", "nao_informado"],
                    },
                    "texto_original": {"type": "string"},
                    "duvida": {"type": "string"},
                },
                "required": [
                    "tipo", "descricao", "quantidade", "valor_unitario",
                    "valor_total", "pagamento", "texto_original", "duvida",
                ],
                "additionalProperties": False,
            },
        },
    },
    "required": ["titulo_pagina", "data_pagina", "observacoes", "itens"],
    "additionalProperties": False,
}


class ErroLeitura(Exception):
    pass


def _fmt_item(i: dict) -> str:
    qtd = f"{float(i.get('quantidade') or 0):g}"
    un = float(i.get("valor_unitario") or 0)
    tot = float(i.get("valor_total") or 0)
    preco = f"R$ {un:.2f} cada, total R$ {tot:.2f}" if tot else "sem preço"
    pag = i.get("pagamento") or "nao_informado"
    return f"{i.get('tipo')} · {i.get('descricao')} · qtd {qtd} · {preco} · pagamento {pag}"


def texto_aprendizado(exemplos: list[dict]) -> str:
    """Transforma correções anteriores em instruções. Cada exemplo: {tipo, texto_original, lido, certo}."""
    if not exemplos:
        return ""
    linhas = ["APRENDIZADO COM A ESCRITA DELA",
              "Estes são casos reais desta mesma caderneta que a dona corrigiu ou confirmou depois de leituras "
              "anteriores. Eles mostram como ela escreve, abrevia e classifica. Siga estes padrões sempre que "
              "aparecer algo parecido (mesma palavra, mesma abreviação, mesmo jeito de escrever número):"]
    for e in exemplos:
        tipo, orig = e.get("tipo"), e.get("texto_original", "")
        if tipo == "corrigido":
            linhas.append(f'- Escrito "{orig}": foi lido como [{_fmt_item(e["lido"])}], '
                          f'mas o certo é [{_fmt_item(e["certo"])}].')
        elif tipo == "confirmado":
            linhas.append(f'- Escrito "{orig}": a leitura [{_fmt_item(e["certo"])}] estava certa '
                          f'(a dúvida "{e.get("duvida", "")}" não precisava).')
        elif tipo == "nao_e_item":
            linhas.append(f'- Escrito "{orig}": NÃO é um lançamento (ela apagou essa linha da leitura).')
        elif tipo == "titulo":
            linhas.append(f'- Página com título "{orig}": os itens dessa página eram do tipo "{e["certo"]["tipo"]}".')
    return "\n".join(linhas)


def ler_foto(imagem_bytes: bytes, media_type: str, api_key: str, ano_atual: int, dica: str = "",
             produtos_conhecidos: list[str] | None = None, exemplos: list[dict] | None = None,
             modelo: str | None = None) -> dict:
    """Envia a foto para o Claude e devolve o dicionário com os itens lidos."""
    modelo = modelo or MODELO
    client = anthropic.Anthropic(api_key=api_key, timeout=300.0)
    instrucoes = INSTRUCOES
    if ARQ_NOTAS.exists():
        notas = re.sub(r"<!--.*?-->", "", ARQ_NOTAS.read_text(encoding="utf-8"), flags=re.S).strip()
        if notas:
            instrucoes += "\nOBSERVAÇÕES DE QUEM MANTÉM O PROGRAMA SOBRE ESTA CADERNETA:\n" + notas + "\n"
    # instruções fixas primeiro (cache), aprendizado depois (muda a cada página salva)
    system = [{"type": "text", "text": instrucoes, "cache_control": {"type": "ephemeral"}}]
    aprendizado = texto_aprendizado(exemplos or [])
    if aprendizado:
        system.append({"type": "text", "text": aprendizado, "cache_control": {"type": "ephemeral"}})
    texto = f"Ano atual: {ano_atual}.\n"
    if dica.strip():
        texto += f"Informação de quem enviou a foto: {dica.strip()}\n"
    if produtos_conhecidos:
        texto += ("Produtos que já existem no cadastro (se a linha for o mesmo produto, use exatamente este nome "
                  "na descricao, para as vendas e compras baterem): " + "; ".join(produtos_conhecidos) + "\n")
    texto += "Leia todas as linhas desta página e devolva os itens."

    try:
        extra = ({"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
                 if modelo in MODELOS_COM_FALLBACK else {})
        resposta = client.beta.messages.create(
            model=modelo,
            max_tokens=16000,
            **extra,
            thinking={"type": "adaptive"},
            output_config={
                "effort": "high",
                "format": {"type": "json_schema", "schema": ESQUEMA},
            },
            system=system,
            messages=[{
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": base64.standard_b64encode(imagem_bytes).decode("ascii"),
                        },
                    },
                    {"type": "text", "text": texto},
                ],
            }],
        )
    except anthropic.AuthenticationError:
        raise ErroLeitura("A chave da API está errada ou foi desativada. Confira em Configurações.")
    except anthropic.PermissionDeniedError:
        raise ErroLeitura("A chave da API não tem permissão. Confira a conta no console da Anthropic.")
    except anthropic.RateLimitError:
        raise ErroLeitura("Muitas leituras seguidas. Espere um minuto e tente de novo.")
    except anthropic.BadRequestError as e:
        msg = str(e)
        if "credit" in msg.lower() or "billing" in msg.lower():
            raise ErroLeitura("A conta da API está sem créditos. Adicione créditos no console da Anthropic.")
        raise ErroLeitura(f"A foto não pôde ser lida: {msg}")
    except anthropic.APIStatusError as e:
        raise ErroLeitura(f"O serviço de leitura respondeu com erro ({e.status_code}). Tente de novo em instantes.")
    except anthropic.APIConnectionError:
        raise ErroLeitura("Sem conexão com a internet. Verifique a internet e tente de novo.")

    if resposta.stop_reason == "refusal":
        raise ErroLeitura("A leitura foi recusada para esta foto. Tente outra foto.")
    if resposta.stop_reason == "max_tokens":
        raise ErroLeitura("A página é muito grande para ler de uma vez. Tire a foto de metade da página por vez.")

    texto_json = next((b.text for b in resposta.content if b.type == "text"), None)
    if not texto_json:
        raise ErroLeitura("Não veio resposta da leitura. Tente de novo.")
    try:
        resultado = json.loads(texto_json)
        resultado["modelo"] = modelo
        u = resposta.usage
        resultado["uso"] = {"entrada": u.input_tokens, "saida": u.output_tokens,
                            "cache_criado": getattr(u, "cache_creation_input_tokens", 0) or 0,
                            "cache_lido": getattr(u, "cache_read_input_tokens", 0) or 0}
        return resultado
    except json.JSONDecodeError:
        raise ErroLeitura("A resposta da leitura veio incompleta. Tente de novo.")
