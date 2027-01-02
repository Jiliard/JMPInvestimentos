"""
Servidor Flask do JMP Investimentos: páginas estáticas e API dos rankings e da análise.
Os dados das ações ficam em memória e são atualizados em segundo plano pelo TradingView;
cada coleta é gravada no banco (Supabase), que serve de reserva e de base do backtesting.
"""

import logging
import sys
import threading
import time
import traceback
from datetime import UTC, datetime, timedelta
from urllib.parse import quote_plus

import numpy as np
import pandas as pd
from flask import Flask, abort, jsonify, request, send_from_directory
from flask_cors import CORS

import coleta
import database
import estrategias
import rotina_diaria
from database import numero_ou_none

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
log = logging.getLogger(__name__)

app = Flask(__name__)
# O front-end na Vercel lê a data dos dados neste cabeçalho
CORS(app, expose_headers=["X-Data-Base"])

IDADE_MAXIMA = timedelta(minutes=5)   # dados mais velhos são atualizados em segundo plano
LIMITE_TAREFA_MIN = 15                # minutos sem terminar para uma tarefa ser dada como presa
ARQUIVOS_PUBLICOS = {"index.html", "script.js", "style.css", "favicon.svg"}
URL_LOGOS = "https://raw.githubusercontent.com/thefintz/icones-b3/main/icones/"

# Estado em memória, compartilhado entre as threads do servidor
_cache = {
    "df": None,                  # última coleta das ações
    "gravou_no_banco": False,    # a última coleta foi gravada com sucesso
    "complementos_em": None,     # dia em que o Ibovespa e os eventos foram gravados
    "liquidez_tentada_em": None, # última tentativa de calcular a liquidez do ano anterior
}
_cache_historico = {}            # data de referência -> (DataFrame, pregão usado)
_cache_liquidez = {}             # ano -> (registros do critério do NEFIN, momento da leitura)
_cache_graficos = {}             # (ticker, período) -> (gráfico, momento da busca)
_tarefas = {}                    # tarefas em segundo plano: chave -> início e thread
_lock_tarefas = threading.Lock()
_lock_primeira_carga = threading.Lock()
_lock_coleta = threading.Lock()
_lock_cache = threading.Lock()   # troca de _cache["df"] entre a coleta e a leitura do banco


# =============================================================================
# AUXILIARES
# =============================================================================
def _para_json(df):
    """Registros para o JSON, sem as colunas de data internas e com NaN/infinito como null."""
    df = df.drop(columns=["updated_at", "data"], errors="ignore")
    df = df.replace([np.inf, -np.inf], np.nan)
    return df.astype(object).where(df.notna(), None).to_dict(orient="records")


def _montar_df(registros):
    """DataFrame padronizado a partir do banco (lista de registros) ou da coleta (DataFrame)."""
    df = estrategias.preparar(registros, database.COLUNAS_NUMERICAS)
    df["logo"] = URL_LOGOS + df["ticker"].str[:4] + ".png"
    return df


def _ler_filtros(args):
    """Parâmetro ausente usa o padrão (liquidez de R$ 500 mil); vazio desliga o filtro."""
    return {chave: padrao if chave not in args else numero_ou_none(args.get(chave))
            for chave, padrao in estrategias.FILTROS_PADRAO.items()}


def _liquidez(ano):
    """
    Critério de liquidez do NEFIN de `ano`, relido a cada hora (a rotina completa as faltas).
    Leitura vazia não fica guardada: o cálculo pode terminar logo depois.
    """
    registros, lido_em = _cache_liquidez.get(ano, (None, None))
    if not registros or database.agora_b3() - lido_em > timedelta(hours=1):
        registros = database.ler_liquidez_anual(ano)
        _cache_liquidez[ano] = (registros, database.agora_b3())
    return registros


def _com_liquidez(df, data_ref):
    """Anexa a liquidez do ano anterior a `data_ref`: (DataFrame, True se havia o critério)."""
    registros = _liquidez(data_ref.year - 1)
    return estrategias.anexar_liquidez(df, registros), bool(registros)


def _desatualizado(momento):
    """True se o dado não tem data, é velho ou está no futuro (gravado em outro fuso)."""
    if momento is None or pd.isna(momento):
        return True
    return abs(database.agora_b3() - momento) > IDADE_MAXIMA


def _em_pregao(momento):
    """Dia útil entre 10h e 19h (o pregão fecha às 17h ou 18h e a API tem 15 min de atraso)."""
    return momento.weekday() < 5 and 10 <= momento.hour < database.HORA_REGISTRO_DEFINITIVO.hour


def _em_segundo_plano(chave, funcao, *args):
    """
    Executa `funcao` em outra thread, no máximo uma vez por chave ao mesmo tempo. Uma tarefa
    que passa de LIMITE_TAREFA_MIN sem terminar é dada como presa: o log mostra onde ela
    parou e uma nova é iniciada, para que não bloqueie as seguintes.
    """
    with _lock_tarefas:
        anterior = _tarefas.get(chave)
        if anterior:
            minutos = (time.monotonic() - anterior["inicio"]) / 60
            if minutos < LIMITE_TAREFA_MIN:
                return
            quadro = sys._current_frames().get(anterior["thread"])
            onde = ("".join(traceback.format_stack(quadro)[-6:]) if quadro
                    else "a thread já terminou")
            log.warning(f"Tarefa {chave} sem terminar há {minutos:.0f} min; "
                        f"iniciando outra. Parada em:\n{onde}")
        registro = {"inicio": time.monotonic(), "thread": None}
        _tarefas[chave] = registro

    def tarefa():
        registro["thread"] = threading.get_ident()
        try:
            funcao(*args)
        except Exception:
            log.exception(f"Falha na tarefa em segundo plano {chave}")
        finally:
            with _lock_tarefas:
                # Uma tarefa presa que foi substituída não apaga o registro da nova
                if _tarefas.get(chave) is registro:
                    del _tarefas[chave]

    threading.Thread(target=tarefa, daemon=True).start()


def _erro(mensagem, status):
    return jsonify({"erro": mensagem}), status


# =============================================================================
# DADOS DAS AÇÕES
# =============================================================================
def _coletar_acoes():
    """Coleta no TradingView, atualiza a memória e depois grava no banco."""
    bruto = coleta.buscar_acoes_tradingview()
    if bruto.empty:
        return None
    df = _montar_df(bruto)
    df["updated_at"] = database.agora_b3()
    with _lock_cache:
        _cache["df"] = df   # memória primeiro: quem está esperando recebe na hora
        _cache["gravou_no_banco"] = False   # até a gravação abaixo terminar
    gravou = database.salvar_coleta(bruto)
    with _lock_cache:
        # Uma coleta mais nova pode ter chegado durante a gravação: o aviso vale só para ela
        if _cache["df"] is df:
            _cache["gravou_no_banco"] = gravou
    return df


def _carregar_do_banco():
    """Usa a última coleta gravada, se a memória ainda estiver vazia."""
    try:
        registros = database.ler_cache()
        df = _montar_df(registros) if registros else None
    except Exception:
        log.exception("Falha ao carregar a última coleta do banco")
        return
    with _lock_cache:   # não substitui uma coleta do TradingView que chegou antes
        if df is not None and _cache["df"] is None:
            _cache["df"] = df


def _primeira_carga(limite_segundos=60):
    """
    Servidor recém-iniciado: busca no TradingView e no banco ao mesmo tempo e responde
    assim que um dos dois põe os dados na memória, sem esperar a gravação no banco.
    """
    banco = threading.Thread(target=_carregar_do_banco, daemon=True)
    banco.start()
    _em_segundo_plano("acoes", _coletar_acoes)
    prazo = time.monotonic() + limite_segundos
    while _cache["df"] is None and time.monotonic() < prazo:
        if not banco.is_alive() and "acoes" not in _tarefas:
            break   # os dois terminaram sem dados
        time.sleep(0.2)


def dados_atuais():
    """Últimos dados em memória; se estiverem velhos, atualiza em segundo plano."""
    if _cache["df"] is None:
        with _lock_primeira_carga:   # vários acessos simultâneos disparam uma só carga
            if _cache["df"] is None:
                _primeira_carga()

    df = _cache["df"]
    if df is not None and _desatualizado(df["updated_at"].max()):
        _em_segundo_plano("acoes", _coletar_acoes)
    return df


def atualizar_agora(intervalo_minimo):
    """
    Coleta imediata (botão de atualizar e rotina cron.yml). Reaproveita a última coleta
    se ela foi gravada no banco há menos de `intervalo_minimo`. None se a API não respondeu.
    """
    with _lock_coleta:
        df = _cache["df"]
        if (df is not None and _cache["gravou_no_banco"]
                and database.agora_b3() - df["updated_at"].max() < intervalo_minimo):
            return df
        return _coletar_acoes()


def dados_historicos(data_ref):
    """(DataFrame, pregão usado) do último pregão registrado até `data_ref`."""
    if data_ref not in _cache_historico:
        registros, pregao = database.ler_historico(data_ref)
        resultado = (_montar_df(registros) if registros else pd.DataFrame(), pregao)
        # Data de hoje ou registro do pregão mais recente ainda podem mudar: não ficam guardados
        if pregao is None or data_ref >= database.pregao_de(database.agora_b3()):
            return resultado
        _cache_historico[data_ref] = resultado
    return _cache_historico[data_ref]


def _registrar_complementos(dia):
    log.info("Registrando o Ibovespa e os eventos do dia...")
    if rotina_diaria.registrar_complementos():
        _cache["complementos_em"] = dia
    else:
        log.warning("Ibovespa e eventos não gravados; "
                    "nova tentativa na próxima chamada da rotina.")


def _ao_iniciar():
    # Fora da importação do módulo: feito nela, travava o gunicorn além do limite de 30 s
    database.inicializar_banco()
    dados_atuais()
    _em_segundo_plano("liquidez", rotina_diaria.registrar_liquidez_anual)


threading.Thread(target=_ao_iniciar, daemon=True).start()


# =============================================================================
# PÁGINAS
# =============================================================================
@app.route("/")
def home():
    return send_from_directory(".", "index.html")


@app.route("/<path:arquivo>")
def arquivos(arquivo):
    if arquivo not in ARQUIVOS_PUBLICOS:   # nunca expõe código, .env ou .git
        abort(404)
    return send_from_directory(".", arquivo)


# =============================================================================
# API: RANKINGS E ROTINAS
# =============================================================================
@app.route("/api/rankings")
def rankings():
    metodo = request.args.get("metodo", "graham")
    if metodo not in estrategias.METODOS:
        return _erro(f"Método '{metodo}' desconhecido.", 400)

    data_texto = (request.args.get("data") or "").strip()
    if data_texto:   # backtesting: só os dados registrados até a data
        try:
            data_ref = datetime.strptime(data_texto, "%Y-%m-%d").date()
        except ValueError:
            return _erro("Data inválida. Use o formato AAAA-MM-DD.", 400)
        if data_ref > database.agora_b3().date():
            return _erro("A data de referência não pode estar no futuro.", 400)
        df, pregao = dados_historicos(data_ref)
        if pregao is None:
            inicio, _ = database.periodo_historico()
            if inicio:
                return _erro(f"Não há pregão registrado até {data_ref:%d/%m/%Y}. "
                             f"O histórico começa em {inicio:%d/%m/%Y}.", 404)
            return _erro("O histórico ainda está vazio.", 404)
        data_base = pregao.isoformat()
        dia = pregao
    else:
        if request.args.get("atualizar") == "1":
            atualizar_agora(timedelta(minutes=1))
        df = dados_atuais()
        if df is None or df.empty:
            return jsonify([])
        momento = df["updated_at"].max()
        data_base = f"{momento:%Y-%m-%dT%H:%M}"
        dia = momento.date()

    filtros = _ler_filtros(request.args)
    df, tem_liquidez = _com_liquidez(df, dia)
    if filtros["liq_min"] is not None and not tem_liquidez:
        return _erro(f"O critério de liquidez de {dia.year - 1} ainda está sendo calculado. "
                     "Tente de novo em alguns minutos ou deixe a liquidez mínima vazia.", 503)
    resposta = jsonify(_para_json(estrategias.ranquear(df, metodo, filtros)))
    resposta.headers["X-Data-Base"] = data_base
    return resposta


@app.route("/api/historico/periodo")
def historico_periodo():
    inicio, fim = database.periodo_historico()
    return jsonify({"inicio": inicio.isoformat() if inicio else None,
                    "fim": fim.isoformat() if fim else None})


@app.route("/api/tickers")
def tickers():
    df = dados_atuais()
    return jsonify([] if df is None else sorted(df["ticker"] + ".SA"))


@app.route("/api/saude")
def saude():
    """
    Chamada a cada 10 min pelo pg_cron do Supabase e pelo manter_acordado.yml, o que impede
    o servidor gratuito de dormir. No pregão, coleta se os dados tiverem mais de 20 min;
    depois das 19h dos dias úteis, coleta uma vez para tornar definitivo o registro do
    pregão e grava uma vez o Ibovespa e os eventos.
    """
    df = _cache["df"]
    agora = database.agora_b3()
    ultima = None if df is None else df["updated_at"].max()
    if _em_pregao(agora):
        precisa_coletar = ultima is None or agora - ultima > timedelta(minutes=20)
    else:   # depois das 19h: falta a coleta que torna o registro definitivo?
        hora_definitivo = datetime.combine(database.pregao_de(agora),
                                           database.HORA_REGISTRO_DEFINITIVO)
        # também coleta de novo se a última coleta não foi gravada no banco
        precisa_coletar = (agora >= hora_definitivo
                           and (ultima is None or ultima < hora_definitivo
                                or not _cache["gravou_no_banco"]))
    if precisa_coletar:
        _em_segundo_plano("acoes", _coletar_acoes)
    if (agora.weekday() < 5 and agora.time() >= database.HORA_REGISTRO_DEFINITIVO
            and _cache["complementos_em"] != agora.date()):
        _em_segundo_plano("complementos", _registrar_complementos, agora.date())
    # Virada do ano: calcula a liquidez do ano anterior sem esperar o servidor reiniciar
    # (no máximo uma tentativa por hora, pois baixa os arquivos anuais da B3)
    tentada = _cache["liquidez_tentada_em"]
    if (not _liquidez(agora.year - 1)
            and (tentada is None or agora - tentada > timedelta(hours=1))):
        _cache["liquidez_tentada_em"] = agora
        _em_segundo_plano("liquidez", rotina_diaria.registrar_liquidez_anual)
    return jsonify({"status": "ok", "dados_em_memoria": df is not None})


@app.route("/api/coletar")
def coletar():
    """Coleta e grava agora (rotina cron.yml); se a última tem menos de 5 min, só confirma."""
    df = atualizar_agora(IDADE_MAXIMA)
    if df is None:
        return _erro("A API do TradingView não retornou dados.", 503)
    if not _cache["gravou_no_banco"]:
        return _erro("Falha ao gravar no banco.", 503)
    momento = df["updated_at"].max()
    return jsonify({"status": "ok", "acoes": len(df), "coleta": f"{momento:%d/%m/%Y %H:%M}",
                    "pregao": f"{database.pregao_de(momento):%d/%m/%Y}"})


# =============================================================================
# API: ANÁLISE DETALHADA
# =============================================================================
# Período -> (dias exibidos, gráfico semanal?)
PERIODOS = {"30 Dias": (31, False), "6 Meses": (183, False), "1 Ano": (366, False),
            "5 Anos": (1827, True), "10 Anos": (3653, True)}
DIAS_AQUECIMENTO = 300   # dias extras para as médias e o IFR já começarem calculados

# Indicadores comparados com o setor e com a B3. Nos múltiplos de preço, a mediana usa
# só valores positivos (P/L ou EBIT/EV negativo indica prejuízo, não ação barata).
COMPARADOS = ["pl", "pvp", "ebit_ev", "dy", "roe", "roic", "margem", "divida_patrimonio"]
MULTIPLOS = {"pl", "pvp", "ebit_ev"}
COLUNAS_GRAFICO = ("open", "high", "low", "close", "volume", "ifr",
                   "media_curta", "media_longa", "ibov", "ibov_base")


def _montar_grafico(ticker, periodo):
    """
    Cotações do Yahoo Finance com IFR(14) de Wilder e médias móveis curta e longa
    (50 e 200 pregões no diário; 10 e 40 semanas no semanal), mais o Ibovespa do período.
    """
    dias, semanal = PERIODOS[periodo]
    intervalo = "1wk" if semanal else "1d"
    fim = time.time()
    inicio = fim - (dias + DIAS_AQUECIMENTO) * 86_400
    df = coleta.buscar_cotacoes_yahoo(f"{ticker}.SA", inicio, fim, intervalo)
    if df.empty:
        return None
    ibov = coleta.buscar_cotacoes_yahoo("^BVSP", inicio, fim, intervalo)

    def media_wilder(serie):
        return serie.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()

    variacao = df["close"].diff()
    ganho = media_wilder(variacao.clip(lower=0))
    perda = media_wilder(-variacao.clip(upper=0))
    df["ifr"] = (100 - 100 / (1 + ganho / perda)).where(perda > 0, 100.0).where(ganho.notna())

    curta, longa = (10, 40) if semanal else (50, 200)
    df["media_curta"] = df["close"].rolling(curta).mean()
    df["media_longa"] = df["close"].rolling(longa).mean()

    desde = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=dias)
    df = df[df["date"] >= desde].copy()
    if df.empty:
        return None
    df["dia"] = df["date"].dt.strftime("%Y-%m-%d")

    # Ibovespa alinhado pelas datas da ação e rebaseado para começar no mesmo preço dela,
    # para que as duas linhas mostrem a variação no período na mesma escala
    df["ibov"] = np.nan
    if not ibov.empty:
        pontos = (ibov.assign(dia=ibov["date"].dt.strftime("%Y-%m-%d"))
                  .drop_duplicates("dia", keep="last"))
        df["ibov"] = df["dia"].map(pontos.set_index("dia")["close"])
    base = df["ibov"].dropna()
    df["ibov_base"] = (df["ibov"] / base.iloc[0] * df.loc[base.index[0], "close"]
                       if len(base) else np.nan)

    return {"datas": df["dia"].tolist(),
            **{c: [numero_ou_none(v) for v in df[c]] for c in COLUNAS_GRAFICO}}


def _atualizar_grafico(ticker, periodo):
    """Busca o gráfico e guarda em memória (o banco guarda só os dados do backtesting)."""
    grafico = _montar_grafico(ticker, periodo)
    if grafico:
        _cache_graficos[(ticker, periodo)] = (grafico, database.agora_b3())
    return grafico


def _comparativo(df, item):
    """Medianas do setor e da B3, entre as ações que atendem à liquidez mínima padrão."""
    df, tem_liquidez = _com_liquidez(df, df["updated_at"].max().date())
    base = estrategias.uma_acao_por_empresa(df)   # PETR3 e PETR4 contam como uma empresa
    if tem_liquidez:
        base = estrategias.aplicar_filtros(base, estrategias.FILTROS_PADRAO)
    setor = base[base["setor"] == item["setor"]]

    def mediana(grupo, coluna):
        valores = grupo[coluna].dropna()
        return numero_ou_none((valores[valores > 0] if coluna in MULTIPLOS else valores).median())

    return {"empresas_setor": len(setor), "empresas_mercado": len(base),
            "indicadores": {c: {"setor": mediana(setor, c), "mercado": mediana(base, c)}
                            for c in COMPARADOS}}


@app.route("/api/analise")
def analise():
    ticker = request.args.get("ticker", "").upper().strip().replace(".SA", "")
    periodo = request.args.get("periodo", "1 Ano")
    if periodo not in PERIODOS:
        periodo = "1 Ano"
    if not ticker:
        return _erro("Nenhum ativo selecionado.", 400)

    df = dados_atuais()
    empresa = None if df is None else df[df["ticker"] == ticker]
    if empresa is None or empresa.empty:
        return _erro(f"Ativo {ticker} não encontrado na base.", 404)
    item = empresa.iloc[0]

    fundamentos = {c: numero_ou_none(item[c]) for c in database.COLUNAS_NUMERICAS + ["ebit_ev"]}
    busca_ri = quote_plus(f"RI Relações com Investidores {item['nome']}")
    fundamentos["links"] = {
        "site_ri": "https://www.google.com/search?q=" + busca_ri,
        "tradingview": f"https://br.tradingview.com/symbols/BMFBOVESPA-{ticker}/",
    }

    # O gráfico já buscado responde na hora; se estiver velho, é atualizado em segundo plano
    grafico, buscado_em = _cache_graficos.get((ticker, periodo), (None, None))
    if grafico is None:
        grafico = _atualizar_grafico(ticker, periodo)
    elif _desatualizado(buscado_em):
        _em_segundo_plano(f"grafico:{ticker}:{periodo}", _atualizar_grafico, ticker, periodo)

    # Evolução dos indicadores registrada no banco (um ponto por pregão)
    historico = [{"dia": r["dia"].isoformat(),
                  **{c: numero_ou_none(v) for c, v in r.items() if c != "dia"}}
                 for r in database.ler_historico_acao(ticker)]

    return jsonify({"ticker": ticker, "nome": item["nome"], "setor": item["setor"],
                    "logo": item["logo"],
                    "excluida_greenblatt": bool(estrategias.excluida_greenblatt(empresa).iloc[0]),
                    "fundamentos": fundamentos, "grafico": grafico,
                    "comparativo": _comparativo(df, item), "historico": historico})


if __name__ == "__main__":
    app.run(debug=True, port=5000)
