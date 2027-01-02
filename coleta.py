"""
Coleta de dados nas APIs financeiras.

- TradingView Scanner: indicadores fundamentalistas de todas as ações da B3.
- Yahoo Finance: cotações para o gráfico e, para o backtesting, fechamento do Ibovespa e
  eventos das ações (dividendos e desdobramentos).
- B3 (arquivo anual COTAHIST): negociação diária do ano anterior, usada no critério de
  liquidez do NEFIN.

Os indicadores vêm prontos da API. Dado ausente fica como NaN (exibido como "N/D") e nunca
é estimado, copiado ou zerado. As únicas contas usam dados da própria API: percentual em
fração, DPA = preço x DY, liquidez em R$ = volume médio x preço e LPA médio dos três
últimos exercícios (critério de Graham).
"""

import datetime
import io
import logging
import re
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests

log = logging.getLogger(__name__)

URL_TRADINGVIEW = "https://scanner.tradingview.com/brazil/scan"
# Símbolo das ações: PETR4.SA; do Ibovespa: ^BVSP
URL_YAHOO = "https://query2.finance.yahoo.com/v8/finance/chart/{simbolo}"
# Limite para abrir a conexão com o Yahoo, separado do limite da resposta: quando o Yahoo
# ignora as conexões, um limite único fazia a rotina noturna passar de 1 hora em silêncio.
LIMITE_CONEXAO_YAHOO = 4
# Ações sem resposta do Yahoo (sem conexão, 429 ou 5xx) para dar a busca de eventos como falha
FALHAS_PARA_DESISTIR = 15
# Tempo total de cada busca de eventos (normal: 1 a 2 min). A rotina noturna faz até duas
# e precisa terminar antes do vigia do app (15 min).
PRAZO_EVENTOS_MIN = 5

CABECALHOS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# Campos pedidos ao TradingView (todos com cobertura verificada para a B3).
CAMPOS_TRADINGVIEW = [
    "name",                               # ticker
    "description",                        # nome da empresa
    "sector",                             # setor (classificação TradingView)
    "industry",                           # indústria (subdivisão do setor)
    "close",                              # cotação
    "average_volume_30d_calc",            # volume médio de 30 pregões (ações)
    "price_earnings_ttm",                 # P/L (12 meses)
    "price_book_fq",                      # P/VP (último trimestre)
    "book_value_per_share_fq",            # VPA
    "earnings_per_share_basic_ttm",       # LPA (12 meses)
    "earnings_per_share_basic_fy_h",      # LPA de cada exercício, do mais recente ao mais antigo
    "dividends_yield_current",            # DY dos últimos 12 meses (%)
    "return_on_equity",                   # ROE (%)
    "return_on_invested_capital",         # ROIC (%)
    "net_margin",                         # margem líquida (%)
    "ebit_ttm",                           # EBIT: lucro operacional (12 meses)
    "enterprise_value_current",           # EV: valor da empresa (ações + dívidas - caixa)
    "earnings_per_share_basic_cagr_5y",   # CAGR do lucro por ação em 5 anos (%)
    "total_equity_fq",                    # patrimônio líquido
    "total_debt",                         # dívida bruta
    "debt_to_equity",                     # dívida / patrimônio
]

# Lote padrão da B3: 4 caracteres + 1 ou 2 dígitos (PETR4, ONCO11); exclui o mercado
# fracionário (PETR4F), que duplicaria a ação. Units (final 11) ficam quando a API as
# classifica como ação; a maioria (TAEE11, SANB11) vem como fundo/ETF e sem indicadores,
# e a empresa entra pelas classes ON/PN (TAEE3, TAEE4).
PADRAO_TICKER = re.compile(r"[A-Z0-9]{4}\d{1,2}")

# Fundos ficam fora do escopo da monografia: FIIs, FIAGROs, FICs, FIPs e
# FISETs negociados com final 11, que não têm balanço de empresa.
INDUSTRIAS_FORA_DO_ESCOPO = {"Real Estate Investment Trusts", "Investment Trusts/Mutual Funds"}
PADRAO_FUNDO = re.compile(r"\b(fundos?|fic|fiset)\b", re.IGNORECASE)


def _numero(valor):
    """Converte o valor da API em float; ausente ou inválido vira NaN."""
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return np.nan
    return numero if np.isfinite(numero) else np.nan


def _percentual(valor):
    """A API envia percentuais como 12.5 (=12,5%); aqui viram fração (0.125)."""
    return _numero(valor) / 100.0


def _lpa_tres_exercicios(historico):
    """LPA dos três últimos exercícios (mais recente primeiro); None se faltar algum ano."""
    anos = [_numero(v) for v in (historico or [])[:3]]
    return anos if len(anos) == 3 and not any(np.isnan(anos)) else None


# =============================================================================
# TRADINGVIEW: INDICADORES FUNDAMENTALISTAS
# =============================================================================
def _consultar_tradingview(colunas, **extras):
    """Pede as `colunas` de todas as ações da B3 ao scanner do TradingView."""
    payload = {
        "markets": ["brazil"],
        "filter": [{"left": "type", "operation": "equal", "right": "stock"}],
        "columns": colunas,
        **extras,
        "range": [0, 1000],  # a B3 tem ~800 papéis (incluindo fracionários)
    }
    resposta = requests.post(URL_TRADINGVIEW, json=payload, headers=CABECALHOS, timeout=25)
    resposta.raise_for_status()
    corpo = resposta.json()
    if corpo.get("totalCount", 0) > payload["range"][1]:
        log.warning(f"O TradingView tem {corpo['totalCount']} papéis; só os "
                    f"{payload['range'][1]} primeiros foram lidos.")
    return corpo.get("data", [])


def _montar_acao(campos):
    """Transforma a resposta bruta de um ativo no registro usado pela plataforma."""
    preco = _numero(campos["close"])
    dy = _percentual(campos["dividends_yield_current"])
    lpa_anos = _lpa_tres_exercicios(campos["earnings_per_share_basic_fy_h"])

    return {
        "ticker": campos["name"],
        "nome": campos["description"] or campos["name"],
        "setor": campos["sector"],   # ausente fica vazio: o Greenblatt exclui quem não tem setor
        "industria": campos["industry"],
        "preco": preco,
        # A API não envia P/L nem P/VP quando o lucro ou o patrimônio são negativos
        "pl": _numero(campos["price_earnings_ttm"]),
        "pvp": _numero(campos["price_book_fq"]),
        "lpa": _numero(campos["earnings_per_share_basic_ttm"]),
        "vpa": _numero(campos["book_value_per_share_fq"]),
        # Graham usa o lucro médio dos três últimos anos (fórmula de Graham)
        "lpa_anos": lpa_anos,
        "lpa_medio_3a": float(np.mean(lpa_anos)) if lpa_anos else np.nan,
        "dy": dy,
        "dpa_12m": preco * dy,   # dividendos por ação nos últimos 12 meses (R$)
        "roe": _percentual(campos["return_on_equity"]),
        "roic": _percentual(campos["return_on_invested_capital"]),
        "margem": _percentual(campos["net_margin"]),
        "ebit": _numero(campos["ebit_ttm"]),
        "ev": _numero(campos["enterprise_value_current"]),
        "crescimento": _percentual(campos["earnings_per_share_basic_cagr_5y"]),
        # Volume financeiro MÉDIO diário, e não o volume parcial do dia
        "liquidez": _numero(campos["average_volume_30d_calc"]) * preco,
        "patrimonio": _numero(campos["total_equity_fq"]),
        "divida_total": _numero(campos["total_debt"]),
        "divida_patrimonio": _numero(campos["debt_to_equity"]),
    }


def buscar_acoes_tradingview():
    """Indicadores de todas as ações da B3 no TradingView (DataFrame vazio em falha)."""
    log.info("Coletando indicadores da B3...")
    try:
        itens = _consultar_tradingview(
            CAMPOS_TRADINGVIEW, sort={"sortBy": "volume", "sortOrder": "desc"})
    except Exception as erro:
        log.error(f"Falha ao buscar os indicadores no TradingView: {erro}")
        return pd.DataFrame()

    acoes = []
    for item in itens:
        valores = item.get("d") or []
        if len(valores) != len(CAMPOS_TRADINGVIEW):
            continue
        campos = dict(zip(CAMPOS_TRADINGVIEW, valores))
        if not PADRAO_TICKER.fullmatch(str(campos["name"])):
            continue
        if (campos["industry"] in INDUSTRIAS_FORA_DO_ESCOPO
                or PADRAO_FUNDO.search(campos["description"] or "")):
            continue
        if not _numero(campos["close"]) > 0:
            continue
        acoes.append(_montar_acao(campos))

    log.info(f"{len(acoes)} ações coletadas.")
    return pd.DataFrame(acoes)


# =============================================================================
# YAHOO FINANCE: HISTÓRICO DE COTAÇÕES PARA O GRÁFICO
# =============================================================================
def buscar_cotacoes_yahoo(simbolo, inicio_ts, fim_ts, intervalo):
    """
    Candles (abertura, máxima, mínima, fechamento, volume) do Yahoo Finance entre os
    timestamps Unix `inicio_ts` e `fim_ts`, com `intervalo` "1d" ou "1wk".
    Retorna um DataFrame com a coluna "date" (UTC), ou vazio.
    """
    url = (f"{URL_YAHOO.format(simbolo=simbolo)}"
           f"?period1={int(inicio_ts)}&period2={int(fim_ts)}&interval={intervalo}")
    for tentativa in range(2):   # o Yahoo recusa pedidos de vez em quando: tenta mais uma vez
        try:
            resposta = requests.get(url, headers=CABECALHOS, timeout=(LIMITE_CONEXAO_YAHOO, 15))
            resposta.raise_for_status()
            resultado = ((resposta.json().get("chart") or {}).get("result") or [None])[0]
            break
        except Exception as erro:
            if tentativa == 1:
                log.error(f"Falha ao buscar {simbolo}: {erro}")
                return pd.DataFrame()
            time.sleep(1.5)

    if not resultado or not resultado.get("timestamp"):
        return pd.DataFrame()

    cotacoes = ((resultado.get("indicators") or {}).get("quote") or [{}])[0]
    df = pd.DataFrame({
        "date": pd.to_datetime(resultado["timestamp"], unit="s"),
        "open": cotacoes.get("open"),
        "high": cotacoes.get("high"),
        "low": cotacoes.get("low"),
        "close": cotacoes.get("close"),
        "volume": cotacoes.get("volume"),
    })

    # O Yahoo envia 0 ou vazio quando o valor ainda não foi consolidado
    precos = ["open", "high", "low", "close"]
    df[precos] = df[precos].apply(pd.to_numeric, errors="coerce").replace(0, np.nan)

    # No último pregão o candle costuma vir vazio e o preço fica só em meta.regularMarketPrice:
    # usa esse preço como fechamento, para o gráfico bater com a cotação exibida.
    meta = resultado.get("meta", {})
    preco_atual = _numero(meta.get("regularMarketPrice"))
    hora = meta.get("regularMarketTime")
    hora_preco = pd.to_datetime(hora, unit="s") if hora else None
    if (len(df) and np.isnan(df["close"].iloc[-1]) and preco_atual > 0
            and hora_preco is not None and hora_preco.date() == df["date"].iloc[-1].date()):
        df.loc[df.index[-1], "close"] = preco_atual

    # Candles sem fechamento são descartados; os demais valores ausentes ficam vazios.
    return df.dropna(subset=["close"]).reset_index(drop=True)


# =============================================================================
# YAHOO FINANCE: IBOVESPA E EVENTOS (BACKTESTING)
# =============================================================================
def _data_b3(timestamp):
    """Timestamp Unix -> data no fuso da B3 (o Yahoo marca eventos às 10h de Brasília)."""
    return pd.to_datetime(timestamp, unit="s", utc=True).tz_convert("America/Sao_Paulo").date()


def buscar_eventos_yahoo(ticker, dias=40, sem_conexao=None):
    """
    Dividendos (R$ por ação, na data ex) e desdobramentos/grupamentos (ações novas por ação
    antiga: 2 = desdobramento 1:2; 0,1 = grupamento 10:1) dos últimos `dias`. Com eles e o
    preço bruto de cada pregão, o retorno total não depende de preços "ajustados", que mudam
    retroativamente. Retorna [(data, ticker, tipo, valor)], vazia em falha; se o Yahoo não
    responder ou recusar o pedido (429 ou 5xx), o ticker vai para `sem_conexao`.
    """
    url = (f"{URL_YAHOO.format(simbolo=ticker + '.SA')}"
           f"?range={dias}d&interval=1d&events=div%7Csplit")
    try:
        resposta = requests.get(url, headers=CABECALHOS, timeout=(LIMITE_CONEXAO_YAHOO, 10))
        resposta.raise_for_status()
        resultado = ((resposta.json().get("chart") or {}).get("result") or [{}])[0] or {}
        eventos = resultado.get("events") or {}
    except (requests.ConnectionError, requests.Timeout) as erro:
        log.error(f"Sem conexão com o Yahoo para os eventos de {ticker}: {erro}")
        if sem_conexao is not None:
            sem_conexao.append(ticker)
        return []
    except Exception as erro:
        log.error(f"Falha ao buscar eventos de {ticker}: {erro}")
        # 429 (excesso de pedidos) e 5xx: o Yahoo recusou o pedido, o que não é "sem eventos"
        status = getattr(getattr(erro, "response", None), "status_code", 0) or 0
        if sem_conexao is not None and (status == 429 or status >= 500):
            sem_conexao.append(ticker)
        return []
    # Evento sem data é ignorado: um registro malformado não pode derrubar a busca toda
    desdobramentos = [(_data_b3(e["date"]), ticker, "desdobramento",
                       _razao(_numero(e.get("numerator")), _numero(e.get("denominator"))))
                      for e in (eventos.get("splits") or {}).values() if e.get("date")]
    # O Yahoo informa o dividendo já dividido pelos desdobramentos posteriores à data ex:
    # multiplica-se de volta para gravar o valor pago por ação na data ex
    linhas = []
    for e in (eventos.get("dividends") or {}).values():
        if not e.get("date"):
            continue
        data_ex, valor = _data_b3(e["date"]), _numero(e.get("amount"))
        for data_desd, _, _, razao in desdobramentos:
            if data_desd > data_ex and np.isfinite(razao) and razao > 0:
                valor *= razao
        linhas.append((data_ex, ticker, "dividendo", valor))
    linhas += desdobramentos
    return [linha for linha in linhas if np.isfinite(linha[3]) and linha[3] > 0]


def _razao(numerador, denominador):
    """Divisão em que denominador zero vira NaN (a linha é descartada) em vez de erro."""
    return numerador / denominador if denominador else np.nan


def buscar_complementos_backtesting(tickers, dias=40):
    """
    Fechamentos do Ibovespa e eventos das ações dos últimos `dias` (a janela recupera dias
    em que a rotina não rodou). Retorna (fechamentos, eventos), ou ([], []) se o Yahoo não
    responder: nada é gravado e a próxima rotina tenta de novo, em vez de gravar eventos
    incompletos.
    """
    agora = pd.Timestamp.now(tz="America/Sao_Paulo")
    inicio = (agora - pd.Timedelta(days=dias)).timestamp()
    ibov = buscar_cotacoes_yahoo("^BVSP", inicio, agora.timestamp(), "1d")
    if ibov.empty:
        log.error("O Yahoo não retornou o Ibovespa; eventos não buscados "
                  "(nova tentativa na próxima rotina).")
        return [], []
    hoje = agora.date()
    fechado = agora.hour >= 19   # o fechamento de hoje só é definitivo depois do pregão
    fechamentos = [(d.date(), float(c)) for d, c in zip(ibov["date"], ibov["close"])
                   if d.date() < hoje or (d.date() == hoje and fechado)]

    sem_conexao = []
    desistir = threading.Event()
    prazo = time.monotonic() + PRAZO_EVENTOS_MIN * 60

    def eventos_de(ticker):
        if desistir.is_set():
            return []
        linhas = buscar_eventos_yahoo(ticker, dias, sem_conexao)
        if len(sem_conexao) >= FALHAS_PARA_DESISTIR or time.monotonic() > prazo:
            desistir.set()
        return linhas

    with ThreadPoolExecutor(max_workers=8) as executor:
        eventos = [e for lista in executor.map(eventos_de, tickers) for e in lista]
    if desistir.is_set():
        log.error(f"Yahoo sem responder (falha em {len(sem_conexao)} ações "
                  f"ou mais de {PRAZO_EVENTOS_MIN} min); eventos não gravados "
                  "(nova tentativa na próxima rotina).")
        return [], []
    log.info(f"Ibovespa: {len(fechamentos)} fechamentos; "
             f"eventos: {len(eventos)} em {len(tickers)} ações.")
    return fechamentos, eventos


def buscar_dividendos_tradingview(tickers):
    """
    Segunda fonte de dividendos: o último dividendo (data ex e R$ por ação) que o
    TradingView informa. Sem histórico nem desdobramentos, mas, gravado a cada rotina,
    cobre um dividendo que o Yahoo omita ou atrase. Mesmo formato de buscar_eventos_yahoo.
    """
    try:
        itens = _consultar_tradingview(
            ["name", "dividend_ex_date_recent", "dividend_amount_recent"])
    except Exception as erro:
        log.error(f"Falha ao buscar os dividendos no TradingView: {erro}")
        return []
    procurados = set(tickers)
    linhas = []
    for item in itens:
        valores = item.get("d") or []
        if len(valores) != 3:
            continue
        ticker, data_ex, valor = valores
        data_ex, valor = _numero(data_ex), _numero(valor)   # fora do formato vira NaN
        if ticker in procurados and data_ex > 0 and np.isfinite(valor) and valor > 0:
            # O TradingView marca a data ex às 11h59 UTC: a data em UTC é a própria data ex
            data = datetime.datetime.fromtimestamp(data_ex, datetime.UTC).date()
            linhas.append((data, ticker, "dividendo", round(valor, 6)))  # tira ruído de float
    if itens and not linhas:   # campo renomeado na API: a reserva pararia sem avisar
        log.warning("O TradingView não informou a data ex de nenhuma ação.")
    log.info(f"TradingView: último dividendo de {len(linhas)} ações.")
    return linhas


# =============================================================================
# B3: LIQUIDEZ DO ANO ANTERIOR (CRITÉRIO DO NEFIN)
# =============================================================================
# NEFIN (FEA-USP), Methodology, seção 3 - Eligibility Criteria. Ação elegível no ano t:
#   1. é a classe de ação mais negociada da empresa (volume total no ano t-1);
#   2. foi negociada em mais de 80% dos pregões do ano t-1 com volume diário acima de
#      R$ 500 mil (se listada durante t-1, conta-se da listagem até o fim do ano);
#   3. foi listada antes de dezembro do ano t-1.
URL_COTAHIST = "https://bvmf.bmfbovespa.com.br/InstDados/SerHist/COTAHIST_A{ano}.ZIP"
VOLUME_DIARIO_NEFIN = 500_000
FRACAO_PREGOES_NEFIN = 0.80


def _ler_cotahist(ano):
    """
    Lê o arquivo anual de cotações da B3 e devolve {ticker: {data: volume em R$}} do mercado
    à vista. Layout oficial: data nas posições 3-10, código de negociação 13-24, tipo de
    mercado 25-27 (010 = à vista) e volume total 171-188 (2 decimais).
    """
    resposta = requests.get(URL_COTAHIST.format(ano=ano), headers=CABECALHOS, timeout=300)
    resposta.raise_for_status()
    negociacao = {}
    with (zipfile.ZipFile(io.BytesIO(resposta.content)) as arquivo,
          arquivo.open(arquivo.namelist()[0]) as linhas):
        for linha in linhas:
            if linha[:2] != b"01" or linha[24:27] != b"010":
                continue
            ticker = linha[12:24].decode("latin-1").strip()
            data = datetime.date(int(linha[2:6]), int(linha[6:8]), int(linha[8:10]))
            volume = int(linha[170:188]) / 100
            dias = negociacao.setdefault(ticker, {})
            dias[data] = dias.get(data, 0.0) + volume
    return negociacao


def buscar_liquidez_anual(tickers, ano):
    """
    Critério de liquidez do NEFIN para `ano` (o ano anterior ao dos rankings). O arquivo do
    ano anterior a `ano` diz se a ação já estava listada no início dele. Retorna um DataFrame
    com uma linha por ação (vazio em falha).
    """
    try:
        negociacao = _ler_cotahist(ano)
        ja_listadas = set(_ler_cotahist(ano - 1))
    except Exception as erro:
        log.error(f"Falha ao ler as cotações da B3 de {ano}: {erro}")
        return pd.DataFrame()
    pregoes = sorted({d for dias in negociacao.values() for d in dias})
    # O último pregão do ano nunca é antes de 28/12 (a B3 não abre no último dia útil do ano):
    # um arquivo que termina antes disso ainda não tem o fim do ano
    if len(pregoes) < 200 or pregoes[-1] < datetime.date(ano, 12, 28):
        log.error(f"Cotações de {ano} incompletas ({len(pregoes)} pregões); "
                  "liquidez não calculada.")
        return pd.DataFrame()
    dezembro = datetime.date(ano, 12, 1)

    linhas = []
    for ticker in tickers:
        dias = negociacao.get(ticker, {})
        # Negociada no ano anterior: listada antes do início do ano. Senão, a entrada na
        # bolsa é o primeiro pregão em que foi negociada no ano.
        entrada = pregoes[0] if ticker in ja_listadas else (min(dias) if dias else None)
        janela = [d for d in pregoes if entrada and d >= entrada]
        dias_acima = sum(1 for d in janela if dias.get(d, 0) > VOLUME_DIARIO_NEFIN)
        # Com m = parte inteira de 0,8 x n + 1, o m-ésimo maior volume do ano (pregão sem
        # negócio conta como zero) é maior que X se, e somente se, a ação teve mais de 80%
        # dos pregões acima de X. Assim o filtro aceita qualquer mínimo digitado.
        volumes = sorted((dias.get(d, 0.0) for d in janela), reverse=True)
        posicao = int(FRACAO_PREGOES_NEFIN * len(volumes)) + 1
        volume_80 = volumes[posicao - 1] if posicao <= len(volumes) else 0.0
        listada = entrada is not None and entrada < dezembro
        linhas.append({
            "ticker": ticker, "ano": ano, "pregoes": len(janela), "dias_acima": dias_acima,
            "volume_ano": float(sum(dias.values())), "volume_80": float(volume_80),
            "listagem": entrada, "listada_antes": bool(listada),
            "elegivel": bool(listada and janela
                             and dias_acima > FRACAO_PREGOES_NEFIN * len(janela)),
        })
    log.info(f"Liquidez de {ano} (B3): {len(linhas)} ações avaliadas, "
             f"{sum(r['elegivel'] for r in linhas)} elegíveis pelo critério do NEFIN.")
    return pd.DataFrame(linhas)
