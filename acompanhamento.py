"""
Acompanhamento mensal do backtesting descrito na monografia.

No primeiro pregão do histórico (16/11/2026), forma-se para cada estratégia uma carteira
com as dez primeiras ações do ranking padrão da plataforma (liquidez mínima de R$ 500 mil
e indicadores sem limite), com pesos iguais, mantida por seis meses. No dia 16 de cada mês
(ou no último pregão antes dele) registra-se a rentabilidade acumulada de cada carteira e
a do Ibovespa desde a formação. O último marco (16/05/2027) é o resultado do teste.

Rentabilidade de cada ação, com o preço bruto gravado a cada pregão e os eventos com
data ex depois da formação e até o marco:

    (preço final × fator de desdobramentos + dividendos recebidos) ÷ preço inicial − 1

Os dividendos não são reinvestidos. Carteira = média simples das ações (pesos iguais).
Ibovespa = variação do índice, que já é de retorno total.

Uso:
    python acompanhamento.py              registra os marcos que já passaram e mostra o resumo
    python acompanhamento.py AAAA-MM-DD   mostra a rentabilidade até essa data, sem gravar o marco
"""

import calendar
import logging
import sys
from datetime import date, datetime, timedelta

import pandas as pd

import coleta
import database
import estrategias

log = logging.getLogger(__name__)

FORMACAO = database.INICIO_HISTORICO
TAMANHO_CARTEIRA = 10
MESES = 6
DIAS_PARA_RECALCULAR = 7   # depois do marco, recalcula por uns dias (eventos chegam atrasados)


def marcos(formacao=FORMACAO):
    """O dia da formação em cada um dos seis meses seguintes (em mês mais curto, o último)."""
    lista = []
    for k in range(1, MESES + 1):
        meses_desde_janeiro = formacao.month - 1 + k
        ano = formacao.year + meses_desde_janeiro // 12
        mes = meses_desde_janeiro % 12 + 1
        lista.append(date(ano, mes, min(formacao.day, calendar.monthrange(ano, mes)[1])))
    return lista


# =============================================================================
# FORMAÇÃO DAS CARTEIRAS
# =============================================================================
def montar_carteiras(formacao=FORMACAO):
    """
    Rankings do pregão `formacao` com os filtros padrão, como a plataforma os mostra.
    Retorna [(estrategia, posicao, ticker, preco_inicial)] ou [] se faltar dado.
    """
    registros, pregao = database.ler_historico(formacao)
    if pregao != formacao:
        log.error(f"Não há registro do pregão de formação {formacao:%d/%m/%Y}.")
        return []
    liquidez = database.ler_liquidez_anual(formacao.year - 1)
    if not liquidez:
        log.error(f"O critério de liquidez de {formacao.year - 1} ainda não foi calculado.")
        return []
    df = estrategias.preparar(registros, database.COLUNAS_NUMERICAS)
    df = estrategias.anexar_liquidez(df, liquidez)
    linhas = []
    for metodo in estrategias.METODOS:
        ranking = estrategias.ranquear(df, metodo, estrategias.FILTROS_PADRAO)
        linhas += [(metodo, int(r["rank"]), r["ticker"], float(r["preco"]))
                   for _, r in ranking.head(TAMANHO_CARTEIRA).iterrows()]
    return linhas


def carteiras(formacao=FORMACAO):
    """Carteiras gravadas; na primeira vez, monta e grava (a lista não muda depois)."""
    gravadas = database.ler_carteiras(formacao)
    if not gravadas:
        linhas = montar_carteiras(formacao)
        if not linhas:
            return []
        database.salvar_carteiras(formacao, linhas)
        gravadas = database.ler_carteiras(formacao)
        log.info(f"Carteiras de {formacao:%d/%m/%Y} gravadas ({len(gravadas)} ações).")
    return gravadas


# =============================================================================
# RENTABILIDADE
# =============================================================================
def completar_eventos(lista, formacao):
    """
    Busca de novo, desde a formação, o Ibovespa e os eventos das ações da carteira. A rotina
    diária só olha os últimos 40 dias: se ficar parada mais que isso, recupera-se aqui.
    """
    dias = (database.agora_b3().date() - formacao).days + 5
    tickers = sorted({item["ticker"] for item in lista})
    fechamentos, eventos = coleta.buscar_complementos_backtesting(tickers, dias)
    if fechamentos:
        database.salvar_complementos(fechamentos, eventos)
    database.salvar_dividendos_reserva(coleta.buscar_dividendos_tradingview(tickers))


def _preco_yahoo(ticker, pregao):
    """Fechamento da ação no pregão pelo Yahoo (para ação que saiu da API), ou None."""
    inicio = datetime.combine(pregao - timedelta(days=7), datetime.min.time()).timestamp()
    fim = datetime.combine(pregao + timedelta(days=1), datetime.min.time()).timestamp()
    df = coleta.buscar_cotacoes_yahoo(f"{ticker}.SA", inicio, fim, "1d")
    if df.empty:
        return None
    df = df[(df["date"].dt.date == pregao) & df["close"].notna()]
    return float(df["close"].iloc[-1]) if not df.empty else None


def _preco_final(ticker, pregao):
    """(data, preço, fonte) no pregão: histórico; senão Yahoo; senão o último registro."""
    data_preco, preco = database.ler_preco(ticker, pregao)
    if data_preco == pregao:
        return pregao, preco, "historico"
    yahoo = _preco_yahoo(ticker, pregao)
    if yahoo:
        return pregao, yahoo, "yahoo"
    return data_preco, preco, "ultimo_registro"   # ação deslistada: vale o último preço


def rentabilidade_acao(ticker, preco_inicial, formacao, pregao):
    """(data_preco, preco_final, fonte, fator, dividendos, retorno) ou None sem preço."""
    data_preco, preco_final, fonte = _preco_final(ticker, pregao)
    if preco_final is None:
        return None
    fator, dividendos = 1.0, 0.0
    for evento in database.ler_eventos(ticker, formacao, pregao):
        if evento["tipo"] == "desdobramento":
            fator *= evento["valor"]
        else:
            dividendos += fator * evento["valor"]   # R$ por ação na data ex × ações que tinha
    retorno = (preco_final * fator + dividendos) / preco_inicial - 1
    return data_preco, preco_final, fonte, fator, dividendos, retorno


def calcular(ate, formacao=FORMACAO):
    """
    Rentabilidade de cada ação e carteira da formação até o último pregão até `ate`.
    Retorna (pregao, acoes, carteiras) ou None se faltar dado.
    """
    lista = carteiras(formacao)
    pregao = database.ultimo_pregao(ate)
    if not lista or pregao is None or pregao <= formacao:
        return None
    completar_eventos(lista, formacao)
    ibov_inicial, ibov_final = database.ler_ibovespa(formacao), database.ler_ibovespa(pregao)
    if not ibov_inicial or not ibov_final:
        log.warning(f"Falta o fechamento do Ibovespa de {formacao:%d/%m/%Y} "
                    f"ou de {pregao:%d/%m/%Y}.")
        return None
    retorno_ibov = ibov_final / ibov_inicial - 1

    acoes, por_estrategia = [], {}
    for item in lista:
        resultado = rentabilidade_acao(item["ticker"], item["preco_inicial"], formacao, pregao)
        if resultado is None:
            log.warning(f"Sem preço de {item['ticker']} até {pregao:%d/%m/%Y}.")
            return None
        acoes.append((item["estrategia"], item["ticker"]) + resultado)
        por_estrategia.setdefault(item["estrategia"], []).append(resultado[-1])
    resumo = [(pregao, estrategia, sum(r) / len(r), ibov_inicial, ibov_final, retorno_ibov)
              for estrategia, r in por_estrategia.items()]
    return pregao, acoes, resumo


def registrar_marcos(hoje=None, formacao=FORMACAO):
    """
    Grava os marcos que já passaram: cada um uma vez e, nos primeiros dias depois dele,
    de novo (UPSERT), para incluir eventos que o Yahoo informar com atraso.
    """
    hoje = hoje or database.agora_b3().date()
    try:
        carteiras(formacao)   # grava a lista já na primeira rotina, antes do primeiro marco
        feitos = {linha["marco"] for linha in database.ler_acompanhamento(formacao)}
        for marco in marcos(formacao):
            recalculo_encerrado = hoje > marco + timedelta(days=DIAS_PARA_RECALCULAR)
            if marco >= hoje or (marco in feitos and recalculo_encerrado):
                continue
            resultado = calcular(marco, formacao)
            if resultado:
                _, acoes, resumo = resultado
                database.salvar_acompanhamento(formacao, marco, acoes, resumo)
                log.info(f"Acompanhamento de {marco:%d/%m/%Y} gravado.")
    except Exception:   # não interrompe a rotina diária; o traceback fica no log
        log.exception("Erro no acompanhamento do backtesting.")


# =============================================================================
# EXECUÇÃO MANUAL
# =============================================================================
def _mostrar(pregao, acoes, resumo):
    print(f"\nRentabilidade de {FORMACAO:%d/%m/%Y} a {pregao:%d/%m/%Y}")
    df = pd.DataFrame(acoes, columns=["estrategia", "ticker", "data_preco", "preco_final",
                                      "fonte", "fator", "dividendos", "retorno"])
    for estrategia, grupo in df.groupby("estrategia", sort=False):
        print(f"\n{estrategia}")
        tabela = grupo.drop(columns="estrategia")
        print(tabela.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    print("\nCarteiras x Ibovespa")
    for _, estrategia, carteira, _, _, ibov in resumo:
        print(f"  {estrategia:<11} {carteira:+8.2%}   Ibovespa {ibov:+8.2%}")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    if len(sys.argv) > 1:
        resultado = calcular(datetime.strptime(sys.argv[1], "%Y-%m-%d").date())
        if not resultado:
            sys.exit("Não foi possível calcular (veja o log).")
        _mostrar(*resultado)
    else:
        registrar_marcos()
        for linha in database.ler_acompanhamento(FORMACAO):
            print(f"{linha['marco']:%d/%m/%Y} ({linha['pregao']:%d/%m}) {linha['estrategia']:<11} "
                  f"{linha['retorno_carteira']:+8.2%}   Ibovespa {linha['retorno_ibovespa']:+8.2%}")
