"""
Camada de persistência no PostgreSQL (Supabase): última coleta, registro diário por pregão
(base do backtesting), Ibovespa, eventos das ações, liquidez anual e carteiras acompanhadas.
A conexão vem da variável de ambiente DATABASE_URL (no desenvolvimento, de um arquivo .env).
"""

import logging
import math
import os
import threading
from contextlib import contextmanager, suppress
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import psycopg2
from psycopg2.extras import RealDictCursor, execute_values

try:
    from dotenv import load_dotenv  # opcional, só para desenvolvimento local
    load_dotenv()
except ImportError:
    pass

log = logging.getLogger(__name__)

URL_BANCO = os.getenv("DATABASE_URL")
URL_SERVIDOR = os.getenv("URL_SERVIDOR", "https://jmpinvestimentos.onrender.com")
FUSO_B3 = ZoneInfo("America/Sao_Paulo")

# Colunas gravadas em acoes_cache e historico_diario (a ordem importa para os INSERTs)
COLUNAS_TEXTO = ["ticker", "nome", "setor", "industria"]
COLUNAS_NUMERICAS = [
    "preco", "pl", "pvp", "dy", "roic", "roe", "margem", "crescimento", "liquidez",
    "lpa", "vpa", "dpa_12m", "evebit", "patrimonio", "divida_total", "divida_patrimonio",
    "lpa_medio_3a", "ebit", "ev",
]
COLUNAS = COLUNAS_TEXTO + COLUNAS_NUMERICAS

# Primeiro pregão com todos os dados das quatro estratégias (o LPA médio de 3 anos
# de Graham passou a ser gravado nesse dia)
INICIO_HISTORICO = datetime(2026, 11, 16).date()

# Uma coleta com menos ações que isso é tratada como parcial (falha da API) e
# não remove do cache as ações que ficaram de fora
MINIMO_ACOES_COLETA_COMPLETA = 200

# A partir desta hora o registro do pregão fica definitivo (depois do fechamento,
# já que a API tem 15 min de atraso)
HORA_REGISTRO_DEFINITIVO = time(19, 0)

MAXIMO_CONEXOES_LIVRES = 5
_conexoes_livres = []
_lock_conexoes = threading.Lock()


def agora_b3():
    """Data/hora atual no fuso da B3, sem tzinfo (formato gravado no banco)."""
    return datetime.now(FUSO_B3).replace(tzinfo=None)


def pregao_de(momento):
    """
    Pregão a que os dados de uma coleta se referem. Antes das 10h a API ainda
    mostra o fechamento do dia anterior; no sábado e no domingo, o de sexta.
    """
    dia = (momento - timedelta(hours=10)).date()
    return dia - timedelta(days=max(0, dia.weekday() - 4))


# =============================================================================
# CONEXÃO
# =============================================================================
def _nova_conexao():
    if not URL_BANCO:
        raise RuntimeError("Variável de ambiente DATABASE_URL não configurada.")
    # Keepalives e tcp_user_timeout: uma conexão que o pooler do Supabase derrubou
    # sem avisar dá erro em segundos, em vez de travar a leitura indefinidamente
    return psycopg2.connect(URL_BANCO, connect_timeout=10, keepalives=1, keepalives_idle=30,
                            keepalives_interval=10, keepalives_count=3,
                            tcp_user_timeout=20000)


def _pegar_conexao():
    """
    Reusa uma conexão livre ou abre outra. A nova é aberta fora da trava: se a
    abertura ficar pendurada, prende só esta thread, e não todo acesso ao banco.
    """
    with _lock_conexoes:
        while _conexoes_livres:
            conexao = _conexoes_livres.pop()
            if not conexao.closed:
                return conexao
    return _nova_conexao()


def _devolver_conexao(conexao, descartar):
    """Guarda a conexão para reuso, ou fecha se estiver quebrada ou já houver muitas livres."""
    if not descartar and not conexao.closed:
        with _lock_conexoes:
            if len(_conexoes_livres) < MAXIMO_CONEXOES_LIVRES:
                _conexoes_livres.append(conexao)
                return
    with suppress(Exception):   # fechar uma conexão já quebrada pode falhar; não importa
        conexao.close()


@contextmanager
def _transacao(dict_cursor=False):
    """
    Cursor em uma transação exclusiva da thread: commit no sucesso, rollback em erro.
    Conexões quebradas (o pooler do Supabase encerra as ociosas) são descartadas.
    """
    conexao = _pegar_conexao()
    descartar = False
    try:
        fabrica = RealDictCursor if dict_cursor else None
        with conexao.cursor(cursor_factory=fabrica) as cursor:
            yield cursor
        conexao.commit()
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        descartar = True
        raise
    except Exception:
        try:
            conexao.rollback()
        except Exception:
            descartar = True
        raise
    finally:
        _devolver_conexao(conexao, descartar)


def _executar(funcao, dict_cursor=False):
    """Executa `funcao(cursor)`; se a conexão estiver morta, tenta mais uma vez."""
    for tentativa in range(2):
        try:
            with _transacao(dict_cursor) as cursor:
                return funcao(cursor)
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            if tentativa == 1:
                raise
            # As outras conexões livres ficaram ociosas o mesmo tempo e podem estar mortas:
            # a nova tentativa abre uma conexão nova
            with _lock_conexoes:
                livres = _conexoes_livres[:]
                _conexoes_livres.clear()
            for conexao in livres:
                _devolver_conexao(conexao, descartar=True)


def testar_conexao():
    """Executa SELECT 1; levanta a exceção do driver se o banco não responder."""
    _executar(lambda cursor: cursor.execute("SELECT 1;"))


def _consultar(sql, parametros=None):
    """Executa um SELECT e devolve a lista de linhas como dicionários."""
    def _buscar(cursor):
        cursor.execute(sql, parametros)
        return cursor.fetchall()
    return _executar(_buscar, dict_cursor=True)


def _ler(descricao, sql, parametros=None):
    """Como `_consultar`, mas em caso de erro registra no log e devolve lista vazia."""
    try:
        return _consultar(sql, parametros)
    except Exception as erro:
        log.error(f"Erro ao ler {descricao}: {erro}")
        return []


def numero_ou_none(valor):
    """Converte para float; NaN, infinito e vazio viram None (NULL no banco, null no JSON)."""
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    return numero if math.isfinite(numero) else None


def _linha_para_tupla(linha):
    """Converte uma linha do DataFrame na tupla de valores esperada pelos INSERTs."""
    textos = tuple(None if linha.get(c) is None else str(linha.get(c)) for c in COLUNAS_TEXTO)
    numeros = tuple(numero_ou_none(linha.get(c)) for c in COLUNAS_NUMERICAS)
    return textos + numeros


def _desde_inicio(registros):
    """Registros com data (primeiro campo) a partir do início do histórico."""
    return [r for r in registros if r[0] >= INICIO_HISTORICO]


def _eventos_unicos(eventos, momento):
    """Um evento por (data, ticker, tipo): no repetido, fica o último."""
    return [e + (momento,) for e in {e[:3]: e for e in eventos}.values()]


# =============================================================================
# CRIAÇÃO DAS TABELAS
# =============================================================================
def _tipo(coluna):
    # DOUBLE PRECISION guarda os valores da API sem arredondar (REAL guardaria só ~7 dígitos)
    return "VARCHAR(150)" if coluna in COLUNAS_TEXTO else "DOUBLE PRECISION"


def _sql_colunas():
    # O ticker fica de fora: é declarado à parte em cada tabela, como chave
    return ",\n".join(f"{c} {_tipo(c)}" for c in COLUNAS[1:])


def _proteger_tabelas(cursor):
    """
    Liga o Row-Level Security em todas as tabelas do esquema public. Sem políticas, a API
    pública do Supabase (papéis anon e authenticated) não lê nem altera nada; a plataforma
    usa o usuário postgres, dono das tabelas, que não é afetado pelo RLS.
    """
    cursor.execute("""
        SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind = 'r' AND NOT c.relrowsecurity;
    """)
    for (tabela,) in cursor.fetchall():
        cursor.execute(f'ALTER TABLE public."{tabela}" ENABLE ROW LEVEL SECURITY;')


def _atualizar_estrutura(cursor):
    """Ajusta tabelas criadas por versões anteriores: colunas novas e REAL -> DOUBLE PRECISION."""
    # Só altera o que falta: ALTER TABLE trava a tabela inteira mesmo quando não muda nada,
    # e esta função roda a cada início do servidor e a cada rotina do GitHub
    cursor.execute("""
        SELECT table_name, column_name, data_type FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name IN ('acoes_cache', 'historico_diario', 'indice_diario', 'eventos_acoes');
    """)
    existentes = {(tabela, coluna): tipo for tabela, coluna, tipo in cursor.fetchall()}
    for tabela in ("acoes_cache", "historico_diario"):
        for coluna in COLUNAS[1:]:
            if (tabela, coluna) not in existentes:
                cursor.execute(
                    f"ALTER TABLE {tabela} ADD COLUMN IF NOT EXISTS {coluna} {_tipo(coluna)};")
    for (tabela, coluna), tipo in existentes.items():
        if tipo == "real":
            cursor.execute(f"ALTER TABLE {tabela} ALTER COLUMN {coluna} TYPE DOUBLE PRECISION;")


def inicializar_banco():
    """Cria as tabelas, se não existirem, e agenda a rotina diária no Supabase."""
    sql = f"""
        CREATE TABLE IF NOT EXISTS acoes_cache (
            ticker VARCHAR(10) PRIMARY KEY,
            {_sql_colunas()},
            updated_at TIMESTAMP NOT NULL
        );
        CREATE TABLE IF NOT EXISTS historico_diario (
            data DATE NOT NULL,
            ticker VARCHAR(10) NOT NULL,
            {_sql_colunas()},
            coletado_em TIMESTAMP NOT NULL,
            PRIMARY KEY (data, ticker)
        );
        CREATE TABLE IF NOT EXISTS indice_diario (
            data DATE PRIMARY KEY,
            ibovespa DOUBLE PRECISION NOT NULL,
            coletado_em TIMESTAMP NOT NULL
        );
        CREATE TABLE IF NOT EXISTS eventos_acoes (
            data DATE NOT NULL,               -- data ex (dividendo) ou de vigência (desdobramento)
            ticker VARCHAR(10) NOT NULL,
            tipo VARCHAR(13) NOT NULL CHECK (tipo IN ('dividendo', 'desdobramento')),
            valor DOUBLE PRECISION NOT NULL,  -- R$ por ação ou ações novas por ação antiga
            coletado_em TIMESTAMP NOT NULL,
            PRIMARY KEY (data, ticker, tipo)
        );
        CREATE TABLE IF NOT EXISTS liquidez_anual (
            ano SMALLINT NOT NULL,                 -- ano de negociação avaliado (t-1)
            ticker VARCHAR(10) NOT NULL,
            pregoes SMALLINT NOT NULL,             -- pregões do ano a partir da listagem
            dias_acima SMALLINT NOT NULL,          -- pregões com volume acima de R$ 500 mil
            volume_ano DOUBLE PRECISION NOT NULL,  -- volume financeiro total do ano (R$)
            volume_80 DOUBLE PRECISION NOT NULL,
                -- volume diário superado em mais de 80% dos pregões
            listagem DATE,
            listada_antes BOOLEAN NOT NULL,        -- listada antes de dezembro do ano
            elegivel BOOLEAN NOT NULL,
            coletado_em TIMESTAMP NOT NULL,
            PRIMARY KEY (ano, ticker)
        );
        CREATE TABLE IF NOT EXISTS carteiras_backtesting (
            formacao DATE NOT NULL,                -- pregão em que a carteira foi montada
            estrategia VARCHAR(10) NOT NULL,
            posicao SMALLINT NOT NULL,             -- posição no ranking (1 a 10)
            ticker VARCHAR(10) NOT NULL,
            preco_inicial DOUBLE PRECISION NOT NULL,
            coletado_em TIMESTAMP NOT NULL,
            PRIMARY KEY (formacao, estrategia, posicao)
        );
        CREATE TABLE IF NOT EXISTS acompanhamento_acoes (
            formacao DATE NOT NULL,
            marco DATE NOT NULL,                   -- dia 16 de cada mês
            estrategia VARCHAR(10) NOT NULL,
            ticker VARCHAR(10) NOT NULL,
            data_preco DATE NOT NULL,              -- pregão do preço final
            preco_final DOUBLE PRECISION NOT NULL,
            fonte_preco VARCHAR(20) NOT NULL,      -- historico, yahoo ou ultimo_registro
            fator_desdobramento DOUBLE PRECISION NOT NULL,  -- ações hoje por ação comprada
            dividendos DOUBLE PRECISION NOT NULL,  -- R$ recebidos por ação comprada
            retorno DOUBLE PRECISION NOT NULL,
            coletado_em TIMESTAMP NOT NULL,
            PRIMARY KEY (formacao, marco, estrategia, ticker)
        );
        CREATE TABLE IF NOT EXISTS acompanhamento_carteiras (
            formacao DATE NOT NULL,
            marco DATE NOT NULL,
            pregao DATE NOT NULL,                  -- último pregão até o marco
            estrategia VARCHAR(10) NOT NULL,
            retorno_carteira DOUBLE PRECISION NOT NULL,
            ibovespa_inicial DOUBLE PRECISION NOT NULL,
            ibovespa_final DOUBLE PRECISION NOT NULL,
            retorno_ibovespa DOUBLE PRECISION NOT NULL,
            coletado_em TIMESTAMP NOT NULL,
            PRIMARY KEY (formacao, marco, estrategia)
        );
    """
    try:
        _executar(lambda cursor: cursor.execute(sql))
        _executar(_atualizar_estrutura)
        _executar(_proteger_tabelas)
        log.info("Tabelas prontas no Supabase.")
    except Exception as erro:
        log.error(f"Erro ao inicializar tabelas: {erro}")
    agendar_rotina()


def agendar_rotina():
    """
    Agenda no próprio Supabase (pg_cron e pg_net) uma chamada a /api/saude a cada 10 min:
    mantém acordado o servidor do Render (o plano gratuito dorme após 15 min sem acesso) e,
    no pregão, faz o servidor coletar e gravar o dia. É mais confiável que o GitHub Actions,
    que fica como reserva. Reagendar com o mesmo nome substitui o anterior.
    """
    sql = f"""
        CREATE EXTENSION IF NOT EXISTS pg_cron;
        CREATE EXTENSION IF NOT EXISTS pg_net WITH SCHEMA extensions;
        SELECT cron.schedule('jmp_rotina_diaria', '*/10 * * * *',
            $$SELECT net.http_get('{URL_SERVIDOR}/api/saude', timeout_milliseconds := 60000)$$);
    """
    try:
        _executar(lambda cursor: cursor.execute(sql))
        log.info("Rotina diária agendada no Supabase (a cada 10 min).")
    except Exception as erro:
        log.error(f"Não foi possível agendar a rotina no Supabase: {erro}")


# =============================================================================
# GRAVAÇÃO
# =============================================================================
def _sem_pregao(cursor, pregao, linhas):
    """
    True se a coleta repete os preços do último pregão registrado: em feriado de dia
    útil a API continua mostrando o fechamento anterior, e esse "dia" não pode entrar
    no histórico com outra data. Num pregão normal, a maioria das cotações muda.
    """
    cursor.execute("""
        SELECT ticker, preco FROM historico_diario
        WHERE data = (SELECT MAX(data) FROM historico_diario WHERE data < %s);
    """, (pregao,))
    anteriores = dict(cursor.fetchall())
    indice_preco = COLUNAS.index("preco")
    precos = {linha[0]: linha[indice_preco] for linha in linhas}
    comuns = [t for t in precos if anteriores.get(t) and precos[t]]
    if len(comuns) < MINIMO_ACOES_COLETA_COMPLETA:
        return False
    iguais = sum(abs(precos[t] / anteriores[t] - 1) < 1e-4 for t in comuns)
    return iguais >= 0.9 * len(comuns)


def salvar_coleta(df):
    """
    Grava uma coleta em uma única transação: atualiza `acoes_cache` (removendo as ações
    que saíram da API) e registra `historico_diario` no pregão a que ela se refere.
    Durante o dia cada coleta atualiza o registro; a primeira a partir das 19h o torna
    definitivo, para que um resultado divulgado à noite não entre no pregão já encerrado.
    Retorna True se a transação foi gravada (também quando, num feriado, só o cache muda).
    """
    if df.empty:
        return False

    lista = ", ".join(COLUNAS)
    atualizacoes = ", ".join(f"{c} = EXCLUDED.{c}" for c in COLUNAS[1:])
    sql_cache = f"""
        INSERT INTO acoes_cache ({lista}, updated_at) VALUES %s
        ON CONFLICT (ticker) DO UPDATE SET {atualizacoes}, updated_at = EXCLUDED.updated_at;
    """
    sql_remover_antigas = "DELETE FROM acoes_cache WHERE NOT (ticker = ANY(%s));"
    sql_historico = f"""
        INSERT INTO historico_diario (data, {lista}, coletado_em) VALUES %s
        ON CONFLICT (data, ticker) DO UPDATE SET {atualizacoes},
            coletado_em = EXCLUDED.coletado_em
        WHERE historico_diario.coletado_em
            < historico_diario.data + TIME '{HORA_REGISTRO_DEFINITIVO}';
    """

    momento = agora_b3()
    pregao = pregao_de(momento)
    linhas = [_linha_para_tupla(linha) for linha in df.to_dict(orient="records")]
    tickers = [linha[0] for linha in linhas]

    def _gravar(cursor):
        execute_values(cursor, sql_cache, [linha + (momento,) for linha in linhas])
        if len(tickers) >= MINIMO_ACOES_COLETA_COMPLETA:
            cursor.execute(sql_remover_antigas, (tickers,))
        if _sem_pregao(cursor, pregao, linhas):
            return False
        execute_values(cursor, sql_historico,
                       [(pregao,) + linha + (momento,) for linha in linhas])
        return True

    try:
        registrou = _executar(_gravar)
        destino = (f"pregão {pregao:%d/%m/%Y}" if registrou
                   else "só no cache: preços iguais ao pregão anterior (feriado)")
        log.info(f"{len(linhas)} ações gravadas (coleta {momento:%d/%m/%Y %H:%M}, {destino}).")
        return True
    except Exception as erro:
        log.error(f"Erro ao gravar coleta: {erro}")
        return False


def salvar_complementos(fechamentos, eventos):
    """Grava os fechamentos do Ibovespa e os eventos das ações (UPSERT). True se gravou."""
    momento = agora_b3()
    fechamentos = _desde_inicio(fechamentos)
    eventos = _desde_inicio(eventos)

    def _gravar(cursor):
        if fechamentos:
            execute_values(cursor, """
                INSERT INTO indice_diario (data, ibovespa, coletado_em) VALUES %s
                ON CONFLICT (data) DO UPDATE SET ibovespa = EXCLUDED.ibovespa,
                    coletado_em = EXCLUDED.coletado_em;
            """, [f + (momento,) for f in fechamentos])
        if eventos:
            execute_values(cursor, """
                INSERT INTO eventos_acoes (data, ticker, tipo, valor, coletado_em) VALUES %s
                ON CONFLICT (data, ticker, tipo) DO UPDATE SET valor = EXCLUDED.valor,
                    coletado_em = EXCLUDED.coletado_em;
            """, _eventos_unicos(eventos, momento))

    try:
        _executar(_gravar)
        log.info(f"Ibovespa ({len(fechamentos)} dias) e eventos ({len(eventos)}) gravados.")
        return True
    except Exception as erro:
        log.error(f"Erro ao gravar Ibovespa e eventos: {erro}")
        return False


def salvar_dividendos_reserva(eventos):
    """
    Grava os dividendos da segunda fonte (TradingView) só onde o Yahoo ainda não gravou;
    o valor do Yahoo, quando vier, substitui o da reserva. True se gravou.
    """
    eventos = _desde_inicio(eventos)
    if not eventos:
        return True
    momento = agora_b3()
    try:
        _executar(lambda cursor: execute_values(cursor, """
            INSERT INTO eventos_acoes (data, ticker, tipo, valor, coletado_em) VALUES %s
            ON CONFLICT (data, ticker, tipo) DO NOTHING;
        """, _eventos_unicos(eventos, momento)))
        return True
    except Exception as erro:
        log.error(f"Erro ao gravar os dividendos do TradingView: {erro}")
        return False


def salvar_liquidez_anual(df):
    """Grava o critério de liquidez do NEFIN de um ano (UPSERT). True se gravou."""
    if df is None or df.empty:
        return False
    momento = agora_b3()
    linhas = [(int(r.ano), r.ticker, int(r.pregoes), int(r.dias_acima), float(r.volume_ano),
               float(r.volume_80), r.listagem, bool(r.listada_antes), bool(r.elegivel), momento)
              for r in df.itertuples()]
    try:
        _executar(lambda cursor: execute_values(cursor, """
            INSERT INTO liquidez_anual (ano, ticker, pregoes, dias_acima, volume_ano, volume_80,
                                        listagem, listada_antes, elegivel, coletado_em)
            VALUES %s
            ON CONFLICT (ano, ticker) DO UPDATE SET pregoes = EXCLUDED.pregoes,
                dias_acima = EXCLUDED.dias_acima, volume_ano = EXCLUDED.volume_ano,
                volume_80 = EXCLUDED.volume_80, listagem = EXCLUDED.listagem,
                listada_antes = EXCLUDED.listada_antes, elegivel = EXCLUDED.elegivel,
                coletado_em = EXCLUDED.coletado_em;
        """, linhas))
        log.info(f"Liquidez de {linhas[0][0]} gravada para {len(linhas)} ações.")
        return True
    except Exception as erro:
        log.error(f"Erro ao gravar a liquidez anual: {erro}")
        return False


# =============================================================================
# LEITURA
# =============================================================================
def ler_liquidez_anual(ano):
    """Critério de liquidez do NEFIN gravado para o ano `ano` (lista de registros)."""
    return _ler(f"a liquidez de {ano}",
                "SELECT ticker, ano, pregoes, dias_acima, volume_ano, volume_80, listagem, "
                "listada_antes, elegivel FROM liquidez_anual WHERE ano = %s;", (ano,))


def ler_cache():
    """Lê a última coleta de todas as ações (primeira carga da plataforma)."""
    return _ler("cache", "SELECT * FROM acoes_cache;")


def tickers_atuais():
    """Tickers da última coleta (as ações negociadas hoje)."""
    linhas = _ler("tickers", "SELECT ticker FROM acoes_cache ORDER BY ticker;")
    return [linha["ticker"] for linha in linhas]


def ler_historico(data_ref):
    """
    Lê o registro do último pregão até `data_ref`. Usar um único pregão evita olhar para
    o futuro e misturar dias diferentes (uma ação deslistada meses antes não "reaparece"
    com dados velhos). Retorna (registros, pregao_utilizado) ou ([], None).
    """
    registros = _ler("histórico", f"""
        SELECT {", ".join(COLUNAS)}, data
        FROM historico_diario
        WHERE data = (SELECT MAX(data) FROM historico_diario WHERE data <= %s);
    """, (data_ref,))
    if not registros:
        return [], None
    return registros, registros[0]["data"]


def ler_historico_acao(ticker):
    """Evolução diária dos indicadores de uma ação (um ponto por pregão registrado)."""
    return _ler(f"histórico de {ticker}", """
        SELECT data AS dia, preco, pl, pvp, dy, roe, roic, margem
        FROM historico_diario WHERE ticker = %s ORDER BY data;
    """, (ticker,))


def periodo_historico():
    """Retorna (primeiro_pregao, ultimo_pregao) registrados, ou (None, None)."""
    linha = _ler("período do histórico",
                 "SELECT MIN(data) AS inicio, MAX(data) AS fim FROM historico_diario;")
    return (linha[0]["inicio"], linha[0]["fim"]) if linha else (None, None)


# =============================================================================
# ACOMPANHAMENTO DO BACKTESTING (carteiras e marcos mensais)
# =============================================================================
def tickers_historico():
    """
    Todas as ações do histórico, inclusive as que já saíram da API: os eventos delas
    continuam sendo buscados, para que as carteiras tenham os dividendos completos.
    """
    linhas = _ler("as ações do histórico", "SELECT DISTINCT ticker FROM historico_diario;")
    return [linha["ticker"] for linha in linhas]


def ler_carteiras(formacao):
    """Ações das carteiras formadas no pregão `formacao`, por estratégia e posição."""
    return _consultar("SELECT estrategia, posicao, ticker, preco_inicial "
                      "FROM carteiras_backtesting "
                      "WHERE formacao = %s ORDER BY estrategia, posicao;", (formacao,))


def salvar_carteiras(formacao, linhas):
    """Grava as carteiras (estrategia, posicao, ticker, preco_inicial); não altera as gravadas."""
    momento = agora_b3()
    _executar(lambda cursor: execute_values(cursor, """
        INSERT INTO carteiras_backtesting
            (formacao, estrategia, posicao, ticker, preco_inicial, coletado_em)
        VALUES %s ON CONFLICT DO NOTHING;
    """, [(formacao,) + linha + (momento,) for linha in linhas]))


def ler_preco(ticker, ate):
    """(data, preço) do último pregão registrado da ação até `ate`, ou (None, None)."""
    linhas = _consultar("SELECT data, preco FROM historico_diario WHERE ticker = %s "
                        "AND data <= %s AND preco IS NOT NULL ORDER BY data DESC LIMIT 1;",
                        (ticker, ate))
    return (linhas[0]["data"], linhas[0]["preco"]) if linhas else (None, None)


def ler_eventos(ticker, depois, ate):
    """
    Eventos da ação com data ex depois de `depois` e até `ate`. No mesmo dia, o desdobramento
    vem antes ('desdobramento' < 'dividendo'): o dividendo já é informado por ação nova.
    """
    return _consultar("SELECT data, tipo, valor FROM eventos_acoes "
                      "WHERE ticker = %s AND data > %s AND data <= %s "
                      "ORDER BY data, tipo;", (ticker, depois, ate))


def ultimo_pregao(ate):
    """Último pregão registrado no histórico até `ate`, ou None."""
    linhas = _consultar("SELECT MAX(data) AS data FROM historico_diario WHERE data <= %s;",
                        (ate,))
    return linhas[0]["data"] if linhas else None


def falta_ibovespa():
    """
    True se o último pregão antes de hoje ainda não tem o Ibovespa. Usada pela rotina de
    reserva do GitHub, que completa só os dias anteriores: o dia de hoje fica com o
    servidor, às 19h, e as duas rotinas não buscam no Yahoo ao mesmo tempo.
    """
    pregao = ultimo_pregao(agora_b3().date() - timedelta(days=1))
    return pregao is not None and ler_ibovespa(pregao) is None


def ler_ibovespa(data):
    """Fechamento do Ibovespa exatamente no pregão `data`, ou None."""
    linhas = _consultar("SELECT ibovespa FROM indice_diario WHERE data = %s;", (data,))
    return linhas[0]["ibovespa"] if linhas else None


def salvar_acompanhamento(formacao, marco, acoes, carteiras):
    """
    Grava um marco (UPSERT: recalcular só atualiza).
    `acoes`: (estrategia, ticker, data_preco, preco_final, fonte_preco, fator, dividendos,
    retorno); `carteiras`: (pregao, estrategia, retorno_carteira, ibovespa_inicial,
    ibovespa_final, retorno_ibovespa).
    """
    momento = agora_b3()

    def _gravar(cursor):
        execute_values(cursor, """
            INSERT INTO acompanhamento_acoes (formacao, marco, estrategia, ticker, data_preco,
                preco_final, fonte_preco, fator_desdobramento, dividendos, retorno, coletado_em)
            VALUES %s
            ON CONFLICT (formacao, marco, estrategia, ticker) DO UPDATE SET
                data_preco = EXCLUDED.data_preco, preco_final = EXCLUDED.preco_final,
                fonte_preco = EXCLUDED.fonte_preco,
                fator_desdobramento = EXCLUDED.fator_desdobramento,
                dividendos = EXCLUDED.dividendos, retorno = EXCLUDED.retorno,
                coletado_em = EXCLUDED.coletado_em;
        """, [(formacao, marco) + linha + (momento,) for linha in acoes])
        execute_values(cursor, """
            INSERT INTO acompanhamento_carteiras (formacao, marco, pregao, estrategia,
                retorno_carteira, ibovespa_inicial, ibovespa_final, retorno_ibovespa, coletado_em)
            VALUES %s
            ON CONFLICT (formacao, marco, estrategia) DO UPDATE SET
                pregao = EXCLUDED.pregao, retorno_carteira = EXCLUDED.retorno_carteira,
                ibovespa_inicial = EXCLUDED.ibovespa_inicial,
                ibovespa_final = EXCLUDED.ibovespa_final,
                retorno_ibovespa = EXCLUDED.retorno_ibovespa, coletado_em = EXCLUDED.coletado_em;
        """, [(formacao, marco) + linha + (momento,) for linha in carteiras])

    _executar(_gravar)


def ler_acompanhamento(formacao):
    """Marcos registrados das carteiras formadas em `formacao`."""
    return _consultar("SELECT marco, pregao, estrategia, retorno_carteira, retorno_ibovespa "
                      "FROM acompanhamento_carteiras WHERE formacao = %s "
                      "ORDER BY marco, estrategia;", (formacao,))
