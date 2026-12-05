"""
Registro diário no banco, sem depender do servidor Flask.

Executado pela rotina cron.yml do GitHub Actions (reserva independente do servidor)
ou manualmente: `python rotina_diaria.py`.

1. Indicadores do TradingView -> acoes_cache e historico_diario.
2. Em qualquer horário, se faltar o Ibovespa de um pregão anterior a hoje: fechamento do
   Ibovespa e eventos dos últimos 40 dias, das ações atuais e das que já saíram da API
   (Yahoo; último dividendo do TradingView como segunda fonte) -> indice_diario e
   eventos_acoes; em seguida, os marcos mensais do acompanhamento (acompanhamento.py).
   O dia de hoje fica com o servidor, às 19h. Assim, mesmo que a rotina noturna do servidor
   falhe, a próxima execução desta reserva, que o GitHub faz em horários variáveis,
   completa os dias que faltam. Gravar duas vezes só atualiza.
3. Critério de liquidez do NEFIN do ano anterior -> liquidez_anual. Calculado na primeira
   rotina do ano; nas seguintes, só para as ações que ainda não têm o registro.
"""

import logging
import os
import sys
from urllib.parse import urlparse

import acompanhamento
import coleta
import database

log = logging.getLogger(__name__)


def registrar_complementos():
    """
    Grava o Ibovespa e os eventos (dividendos e desdobramentos) das ações atuais e de
    todas as que já passaram pelo histórico, mesmo as que saíram da API, para que o
    retorno de qualquer carteira continue completo. Depois, registra os marcos mensais do acompanhamento.
    True se gravou o Ibovespa e os eventos.
    """
    tickers = sorted(set(database.tickers_atuais()) | set(database.tickers_historico()))
    fechamentos, eventos = coleta.buscar_complementos_backtesting(tickers)
    gravou = bool(fechamentos) and database.salvar_complementos(fechamentos, eventos)
    # Segunda fonte, gravada mesmo se o Yahoo falhar; depois dele, para não sobrepor seus valores
    database.salvar_dividendos_reserva(coleta.buscar_dividendos_tradingview(tickers))
    if gravou:
        acompanhamento.registrar_marcos()
    return gravou


def registrar_liquidez_anual():
    """
    Grava o critério de liquidez do NEFIN do ano anterior para as ações atuais que ainda
    não o têm (no começo do ano, todas). True se não faltava nada ou se gravou.
    """
    ano = database.agora_b3().year - 1
    feitos = {r["ticker"] for r in database.ler_liquidez_anual(ano)}
    faltando = [t for t in database.tickers_atuais() if t not in feitos]
    if not faltando:
        return True
    return database.salvar_liquidez_anual(coleta.buscar_liquidez_anual(faltando, ano))


def _aviso(mensagem):
    """No GitHub Actions, a linha ::warning vira um aviso no resumo da execução."""
    mensagem = " ".join(str(mensagem).split())
    if os.getenv("GITHUB_ACTIONS"):
        print(f"::warning title=Coleta direta::{mensagem}")
    else:
        log.warning(mensagem)


def executar():
    """Coleta e grava o pregão. Retorna True se a coleta foi gravada."""
    try:
        database.testar_conexao()
    except Exception as erro:
        host = urlparse(database.URL_BANCO or "").hostname or "DATABASE_URL vazia"
        _aviso(f"Sem conexão com o banco ({host}): {erro}")
        return False
    database.inicializar_banco()

    gravou = False
    df = coleta.buscar_acoes_tradingview()
    if df.empty:
        _aviso("O TradingView não retornou dados (falha da API ou acesso recusado a este servidor).")
    elif not database.salvar_coleta(df):
        _aviso("Falha ao gravar a coleta no banco (detalhes no log).")
    else:
        gravou = True

    # Independe da coleta acima: o Ibovespa e os eventos vêm do Yahoo. Só busca se faltar
    # um pregão anterior a hoje, para não repetir 377 pedidos ao Yahoo a cada execução nem
    # buscar ao mesmo tempo que o servidor, que registra o dia de hoje às 19h.
    try:
        falta = database.falta_ibovespa()
    except Exception as erro:
        _aviso(f"Não foi possível verificar se falta o Ibovespa no banco: {erro}")
        falta = False
    if falta and not registrar_complementos():
        _aviso("Não foi possível registrar o Ibovespa e os eventos.")
    if gravou and not registrar_liquidez_anual():
        _aviso("Indicadores gravados, mas não foi possível registrar a liquidez do ano anterior.")
    return gravou


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    sys.exit(0 if executar() else 1)   # código diferente de 0 marca a execução como falha
