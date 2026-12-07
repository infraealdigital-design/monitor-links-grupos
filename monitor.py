#!/usr/bin/env python3
"""
Monitor dos links de grupo (Sendflow → WhatsApp).

A cada execução, para cada campanha do config.json:
  1. PÁGINA    – abre cada página e confere se o botão aponta para o link da Sendflow definido.
  2. SENDFLOW  – abre o link da Sendflow e confere se ele manda para um convite do WhatsApp.
  3. WHATSAPP  – abre o convite e confere se mostra o nome de um grupo (convite válido).

Manda alerta no Telegram quando algo quebra e outro quando volta ao normal (não repete o mesmo
alerta a cada execução; se continuar quebrado, lembra a cada "lembrete_minutos"). Nos horários de
"relatorios" do config.json manda um relatório de status (tudo ok / o que está fora / quedas nas últimas 24h).

Só usa a biblioteca padrão do Python. Variáveis de ambiente: TELEGRAM_TOKEN e TELEGRAM_CHAT_ID
(sem elas, só imprime na tela — útil para testar).
"""
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

PASTA = os.path.dirname(os.path.abspath(__file__))
ARQ_CONFIG = os.path.join(PASTA, "config.json")
ARQ_ESTADO = os.path.join(PASTA, "estado", "estado.json")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
BRT = timezone(timedelta(hours=-3))
TENTATIVAS = 3          # tentativas por verificação antes de considerar falha
ESPERA = 8              # segundos entre tentativas
FALHAS_REDE_P_ALERTAR = 3  # "não consegui abrir" só vira alerta depois de N execuções seguidas


class SemRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


_abridor_sem_redirect = urllib.request.build_opener(SemRedirect)


def baixar(url, seguir=True):
    """Retorna (status, location, corpo). Erros de rede levantam OSError."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "pt-BR,pt;q=0.9"})
    abridor = urllib.request.build_opener() if seguir else _abridor_sem_redirect
    try:
        with abridor.open(req, timeout=25) as r:
            return r.status, r.headers.get("Location"), r.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        corpo = e.read().decode("utf-8", "ignore") if e.fp else ""
        return e.code, e.headers.get("Location"), corpo


def sem_query(url):
    p = urllib.parse.urlsplit(url)
    return f"{p.scheme}://{p.netloc}{p.path}".rstrip("/")


def links_sendflow(corpo):
    corpo = html.unescape(corpo)
    return sorted({sem_query(m) for m in re.findall(r"https?://sndflw\.com/i/[A-Za-z0-9]+", corpo)})


# ---------------------------------------------------------------- verificações
def checar_pagina(url, link_esperado):
    """(ok, problema, rede_falhou)"""
    ultimo = ""
    for t in range(TENTATIVAS):
        try:
            st, _, corpo = baixar(url)
        except OSError as e:
            ultimo = f"não consegui abrir a página ({e.__class__.__name__})"
            time.sleep(ESPERA)
            continue
        if st != 200:
            return False, f"a página respondeu com erro {st}", False
        achados = links_sendflow(corpo)
        if sem_query(link_esperado) in achados:
            return True, "", False
        if achados:
            return False, "o botão aponta para outro link: " + ", ".join(achados), False
        return False, "não encontrei nenhum link da Sendflow na página", False
    return False, ultimo, True


def checar_sendflow_whatsapp(link):
    """Retorna dict com ok, etapa ('SENDFLOW'/'WHATSAPP'), problema, grupo, convite, rede_falhou."""
    problema, etapa, rede = "", "SENDFLOW", False
    for t in range(TENTATIVAS):
        if t:
            time.sleep(ESPERA)
        try:
            st, loc, corpo = baixar(link, seguir=False)
        except OSError as e:
            etapa, problema, rede = "SENDFLOW", f"não consegui abrir o link da Sendflow ({e.__class__.__name__})", True
            continue
        if not (300 <= st < 400 and loc and "chat.whatsapp.com/" in loc):
            texto = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", corpo))[:120].strip()
            etapa, rede = "SENDFLOW", False
            problema = f"o link não mandou para um convite do WhatsApp (resposta {st}{' → ' + loc if loc else ''}{' · ' + texto if texto else ''})"
            continue
        try:
            st2, _, pag = baixar(loc)
        except OSError as e:
            etapa, problema, rede = "WHATSAPP", f"não consegui abrir o convite {loc} ({e.__class__.__name__})", True
            continue
        m = re.search(r'<meta property="og:title" content="([^"]*)"', pag)
        nome = html.unescape(m.group(1)).strip() if m else ""
        if st2 == 200 and nome:
            return {"ok": True, "grupo": nome, "convite": loc}
        if st2 == 200 and m is None:
            # página do WhatsApp mudou de formato (ou bloqueio): não dá para afirmar que o convite caiu
            etapa, problema, rede = "WHATSAPP", f"a página do convite {loc} veio num formato que não reconheço", True
            continue
        etapa, rede = "WHATSAPP", False
        problema = f"o convite {loc} não mostra nenhum grupo (convite redefinido, grupo apagado ou link inválido)"
    return {"ok": False, "etapa": etapa, "problema": problema, "rede_falhou": rede}


# ---------------------------------------------------------------- alertas e estado
def telegram(texto):
    token, chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    print("\n[TELEGRAM]\n" + texto + "\n")
    if not token or not chat:
        return
    dados = urllib.parse.urlencode({"chat_id": chat, "text": texto, "disable_web_page_preview": "true"}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", dados, timeout=20).read()
    except Exception as e:  # noqa: BLE001
        print("Falha ao enviar para o Telegram:", e, file=sys.stderr)


def milhar(n):
    return f"{n:,}".replace(",", ".")


def grupos_da_campanha(release_id):
    """Lê os grupos da campanha na API da Sendflow (precisa de SENDFLOW_API_KEY). Retorna lista ou levanta erro."""
    chave = os.environ.get("SENDFLOW_API_KEY")
    if not chave:
        return None
    req = urllib.request.Request(
        f"https://sendapi.sendflow.pro/releases/{urllib.parse.quote(release_id)}/groups",
        headers={"Authorization": f"Bearer {chave}", "Accept": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        dados = json.loads(r.read().decode("utf-8"))
    # a API pode devolver [..], [[..]] ou {"items": [..]}
    if isinstance(dados, dict):
        dados = dados.get("items") or dados.get("groups") or dados.get("data") or []
    while isinstance(dados, list) and len(dados) == 1 and isinstance(dados[0], list):
        dados = dados[0]
    return [g for g in dados if isinstance(g, dict)]


def bloco_leads(camp, estado, agora):
    """Linhas do relatório com a contagem de pessoas nos grupos. Lista vazia se não houver chave da API."""
    release_id = camp.get("release_id") or urllib.parse.urlsplit(camp["link_sendflow"]).path.rstrip("/").split("/")[-1]
    try:
        gs = grupos_da_campanha(release_id)
    except Exception as e:  # noqa: BLE001
        print("Não consegui ler os grupos na Sendflow:", e, file=sys.stderr)
        return [f"👥 {camp['nome']}: não consegui ler a contagem na Sendflow agora ({e.__class__.__name__})."]
    if gs is None:
        return []
    total = sum(int(g.get("participantsAmount") or 0) for g in gs)
    admins = sum(len(g.get("admins") or []) for g in gs)
    leads = max(total - admins, 0)
    linhas = [f"👥 Leads nos grupos · {camp['nome']}: {milhar(leads)}"]
    anterior = estado.setdefault("leads", {}).get(release_id)
    if anterior:
        dif = leads - anterior["leads"]
        quando = datetime.fromisoformat(anterior["em"]).strftime("%d/%m %H:%M")
        linhas.append(f"   {'+' if dif >= 0 else ''}{milhar(dif)} desde o último relatório ({quando})")
    linhas.append(f"   {len(gs)} grupos · {milhar(total)} participantes (menos {admins} administradores)")
    cheios = sum(1 for g in gs if g.get("full"))
    if cheios:
        linhas.append(f"   {cheios} grupo(s) marcados como cheios na Sendflow")
    abertos = sorted((g for g in gs if not g.get("full")), key=lambda g: int(g.get("participantsAmount") or 0))[:4]
    if abertos:
        linhas.append("   Mais vazios: " + " · ".join(
            f"{(g.get('name') or '').split(' ')[0]} {milhar(int(g.get('participantsAmount') or 0))}" for g in abertos))
    estado["leads"][release_id] = {"leads": leads, "em": agora.isoformat()}
    return linhas


def carregar(arq, padrao):
    try:
        with open(arq, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return padrao


def main():
    cfg = carregar(ARQ_CONFIG, None)
    if not cfg:
        sys.exit("config.json não encontrado ou inválido")
    estado = carregar(ARQ_ESTADO, {"falhas": {}, "rede": {}, "resumo_em": ""})
    agora = datetime.now(BRT)
    carimbo = agora.strftime("%d/%m %H:%M")
    falhas_antes = estado.get("falhas", {})
    rede = estado.get("rede", {})
    falhas_agora, grupos, verificados = {}, [], set()

    for camp in cfg["campanhas"]:
        nome, link = camp["nome"], camp["link_sendflow"]
        for url in camp.get("paginas", []):
            chave = f"PAGINA|{url}"
            verificados.add(chave)
            ok, prob, falha_rede = checar_pagina(url, link)
            if ok:
                rede.pop(chave, None)
            elif falha_rede:
                rede[chave] = rede.get(chave, 0) + 1
                if rede[chave] >= FALHAS_REDE_P_ALERTAR:
                    falhas_agora[chave] = f"🔴 PÁGINA · {nome}\n{url}\nProblema: {prob}"
            else:
                rede.pop(chave, None)
                falhas_agora[chave] = f"🔴 PÁGINA · {nome}\n{url}\nProblema: {prob}\nLink esperado: {link}"
            print(f"[{'OK' if ok else 'FALHA'}] página {url} {prob}")

        chave = f"LINK|{link}"
        verificados.add(chave)
        r = checar_sendflow_whatsapp(link)
        if r["ok"]:
            rede.pop(chave, None)
            grupos.append(f"• {nome}: {r['grupo']}")
            print(f"[OK] {link} → {r['convite']} → {r['grupo']}")
        else:
            txt = f"🔴 {r['etapa']} · {nome}\nLink: {link}\nProblema: {r['problema']}"
            if r["rede_falhou"]:
                rede[chave] = rede.get(chave, 0) + 1
                if rede[chave] >= FALHAS_REDE_P_ALERTAR:
                    falhas_agora[chave] = txt
            else:
                rede.pop(chave, None)
                falhas_agora[chave] = txt
            print(f"[FALHA] {link} {r['problema']}")

    # ---- alertas: novo problema → alerta na hora; problema que continua → lembrete a cada N min; resolvido → aviso
    lembrete_min = int(cfg.get("lembrete_minutos", 60))
    historico = [h for h in estado.get("historico", []) if h.get("fim", agora.isoformat()) >= (agora - timedelta(days=3)).isoformat()]
    abertos = {}
    for chave, txt in falhas_agora.items():
        antes = falhas_antes.get(chave)
        if not isinstance(antes, dict):  # problema novo
            telegram(f"{txt}\n\n⏰ {carimbo} · os leads podem não estar entrando no grupo. Confira agora.")
            abertos[chave] = {"txt": txt, "desde": agora.isoformat(), "ultimo_alerta": agora.isoformat()}
            continue
        desde = datetime.fromisoformat(antes["desde"])
        ultimo = datetime.fromisoformat(antes["ultimo_alerta"])
        abertos[chave] = {"txt": txt, "desde": antes["desde"], "ultimo_alerta": antes["ultimo_alerta"]}
        if agora - ultimo >= timedelta(minutes=lembrete_min):
            minutos = int((agora - desde).total_seconds() // 60)
            telegram(f"⏳ AINDA FORA DO AR há {minutos} min\n{txt}\n\n⏰ {carimbo}")
            abertos[chave]["ultimo_alerta"] = agora.isoformat()
    for chave, antes in falhas_antes.items():
        if chave in falhas_agora or chave not in verificados:  # tirado do config.json → some sem aviso
            continue
        alvo = chave.split("|", 1)[1]
        if isinstance(antes, dict):
            minutos = int((agora - datetime.fromisoformat(antes["desde"])).total_seconds() // 60)
            historico.append({"alvo": alvo, "inicio": antes["desde"], "fim": agora.isoformat(), "minutos": minutos})
            telegram(f"✅ Voltou ao normal ({carimbo}) · ficou {minutos} min com problema\n{alvo}")
        else:
            telegram(f"✅ Voltou ao normal ({carimbo})\n{alvo}")

    # ---- relatórios de status nos horários do config.json (ex.: 09:00, 13:00, 18:00, 22:00)
    hoje = agora.strftime("%Y-%m-%d")
    enviados = [e for e in estado.get("relatorios_enviados", []) if e.startswith(hoje)]
    vencidos = [h for h in cfg.get("relatorios", ["09:00"]) if agora.strftime("%H:%M") >= h and f"{hoje} {h}" not in enviados]
    forcar = os.environ.get("FORCAR_RELATORIO", "").lower() in ("1", "true")  # "Run workflow" manual
    if vencidos or forcar:
        if abertos:
            linhas = [f"🔴 {len(abertos)} problema(s) AGORA:"] + [
                f"• {k.split('|', 1)[1]} (há {int((agora - datetime.fromisoformat(v['desde'])).total_seconds() // 60)} min)" for k, v in abertos.items()]
        else:
            linhas = ["✅ Tudo funcionando: páginas com o link certo, Sendflow e convite do WhatsApp ok."]
        desde_ultimo = (agora - timedelta(hours=24)).isoformat()
        quedas = [q for q in historico if q["fim"] >= desde_ultimo]
        linhas.append("")
        linhas.append("Grupo recebendo os leads agora:")
        linhas += grupos or ["— (não consegui confirmar)"]
        linhas.append("")
        for camp in cfg["campanhas"]:
            bloco = bloco_leads(camp, estado, agora)
            if bloco:
                linhas += bloco + [""]
        if quedas:
            linhas.append(f"Últimas 24h: {len(quedas)} queda(s), total de {sum(q['minutos'] for q in quedas)} min fora do ar.")
        else:
            linhas.append("Últimas 24h: nenhuma queda registrada.")
        telegram(f"📋 Relatório do monitor de links · {carimbo}\n" + "\n".join(linhas))
        enviados += [f"{hoje} {x}" for x in vencidos]
    estado["relatorios_enviados"] = enviados

    estado.update({"falhas": abertos, "rede": rede, "historico": historico, "ultima_execucao": agora.isoformat()})
    os.makedirs(os.path.dirname(ARQ_ESTADO), exist_ok=True)
    with open(ARQ_ESTADO, "w", encoding="utf-8") as f:
        json.dump(estado, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
